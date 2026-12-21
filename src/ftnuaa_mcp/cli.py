"""Lightweight CLI wrapper for ftnuaa_mcp."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .auth import parse_import_text, save_auth_file, save_cookie_file
from .browser_login import LoginError, browser_login, sync_credentials_over_ssh, terminal_url_login
from .client import FtnuaaClient
from .config import Settings, load_settings
from .downloader import download_course_replays, download_lesson_materials, download_lesson_video


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def render_client_config(client_name: str) -> str:
    py_path = Path(os.path.abspath(sys.executable)).as_posix()
    name = client_name.strip().lower()
    if name == "codex":
        return (
            f"codex mcp add ftnuaa_mcp -- \"{py_path}\" -m ftnuaa_mcp.server\n\n"
            "# 或写入 ~/.codex/config.toml:\n"
            "[mcp_servers.ftnuaa_mcp]\n"
            f'command = "{py_path}"\n'
            'args = ["-m", "ftnuaa_mcp.server"]\n'
            "tool_timeout_sec = 600"
        )
    server_entry: dict[str, Any] = {
        "command": py_path,
        "args": ["-m", "ftnuaa_mcp.server"],
    }
    if name == "antigravity":
        server_entry["timeoutSeconds"] = 600
    return json.dumps({"mcpServers": {"ftnuaa_mcp": server_entry}}, ensure_ascii=False, indent=2)


def _verify_online(settings: Settings) -> dict[str, Any]:
    with FtnuaaClient(settings) as client:
        user = client.get_current_user()
        courses = client.list_courses()
    return {
        "ok": True,
        "user": user,
        "course_count": len(courses),
    }


def _cmd_login(args: argparse.Namespace, settings: Settings) -> int:
    try:
        if args.auto:
            profile_dir = Path(args.profile_dir).expanduser() if args.profile_dir else None
            saved = browser_login(
                settings,
                browser_path=args.browser,
                profile_dir=profile_dir,
                timeout_sec=args.timeout,
                keep_open=args.keep_open,
                out=sys.stderr,
            )
        else:
            saved = terminal_url_login(
                settings,
                open_browser=args.open,
                inp=sys.stdin,
                out=sys.stderr,
            )
    except LoginError as exc:
        print(f"登录失败: {exc}", file=sys.stderr)
        return 1

    result: dict[str, Any] = {"ok": True, "saved": saved}
    if not args.no_verify:
        try:
            refreshed = load_settings(settings.project_root)
            result["online"] = _verify_online(refreshed)
        except Exception as exc:
            result["online"] = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}

    if args.sync_to:
        files_to_sync = [
            Path(p) for p in (saved.get("auth_file"), saved.get("cookie_file")) if p
        ]
        try:
            result["sync"] = sync_credentials_over_ssh(args.sync_to, files_to_sync)
        except LoginError as exc:
            result["ok"] = False
            result["sync"] = {"ok": False, "error": str(exc)}
            _print_json(result)
            return 1

    _print_json(result)
    return 0


def _cmd_auth_import(args: argparse.Namespace, settings: Settings) -> int:
    if args.source == "-":
        raw = sys.stdin.read()
    else:
        src = Path(args.source).expanduser()
        if not src.is_file():
            print(f"找不到源文件: {src}", file=sys.stderr)
            return 1
        raw = src.read_text(encoding="utf-8-sig")

    try:
        parsed = parse_import_text(raw)
    except ValueError as exc:
        print(f"导入失败: {exc}", file=sys.stderr)
        return 1

    saved_auth: Path | None = None
    saved_cookie: Path | None = None
    if parsed["jwt_token"]:
        auth_target = settings.auth_file or (settings.project_root / "auth.json")
        saved_auth = save_auth_file(auth_target, parsed["jwt_token"], parsed["refresh_token"])
    if parsed["cookies"]:
        cookie_target = settings.cookie_file or (settings.project_root / "cookie.json")
        saved_cookie = save_cookie_file(cookie_target, parsed["cookies"])

    result: dict[str, Any] = {
        "ok": True,
        "detected_format": parsed["detected_format"],
        "auth_file": str(saved_auth) if saved_auth else None,
        "cookie_file": str(saved_cookie) if saved_cookie else None,
        "has_jwt": bool(parsed["jwt_token"]),
        "cookie_count": len(parsed["cookies"]),
    }
    if not args.no_verify:
        try:
            refreshed = load_settings(settings.project_root)
            result["online"] = _verify_online(refreshed)
        except Exception as exc:
            result["online"] = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
    _print_json(result)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ftnuaa-cli", description="NUAA Feitian Cloud Classroom CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_health = sub.add_parser("health", help="Inspect local credentials and optionally test online login")
    p_health.add_argument("--online", action="store_true", help="Call /v1/currentuser to verify session")

    p_login = sub.add_parser(
        "login",
        help="Print clickable login URL and paste returned JSON (default, works headless & cross-platform); pass --auto for Edge/Chrome auto-capture",
    )
    p_login.add_argument("--open", action="store_true", help="Also try opening the login URL in the default browser")
    p_login.add_argument("--auto", action="store_true", help="Use visible Edge/Chrome CDP auto-capture mode (zero copy-paste, desktop only)")
    p_login.add_argument("--browser", default="", help="[--auto] Explicit path to Edge/Chrome/Chromium executable")
    p_login.add_argument("--profile-dir", default="", help="[--auto] Persistent browser profile dir (default: .ftnuaa/browser_profile)")
    p_login.add_argument("--timeout", type=float, default=300.0, help="[--auto] Login timeout in seconds")
    p_login.add_argument("--keep-open", action="store_true", help="[--auto] Keep browser window open after saving credentials")
    p_login.add_argument("--no-verify", action="store_true", help="Skip online verification after saving credentials")
    p_login.add_argument("--sync-to", default="", help="Optional SSH destination <host>[:<remote_dir>] to sync saved credentials")

    p_auth = sub.add_parser("auth", help="Credential management utilities")
    auth_sub = p_auth.add_subparsers(dest="auth_command", required=True)
    p_import = auth_sub.add_parser("import", help="Import credentials from cURL, cookie.json, cookies.txt, auth.json, JWT, or Cookie header")
    p_import.add_argument("source", help="Input file path, or '-' to read from stdin")
    p_import.add_argument("--no-verify", action="store_true", help="Skip online verification after import")

    p_cfg = sub.add_parser("config", help="Print ready-to-paste MCP client configuration snippet")
    p_cfg.add_argument("client", choices=("antigravity", "codex", "claude", "cursor", "generic"))

    sub.add_parser("terms", help="List academic terms")

    p_courses = sub.add_parser("courses", help="List courses")
    p_courses.add_argument("--term-id", type=int, default=None)
    p_courses.add_argument("--keyword", default="")
    p_courses.add_argument("--all-terms", action="store_true")

    p_lessons = sub.add_parser("lessons", help="List lessons for a teaching class")
    p_lessons.add_argument("tecl_id", type=int)
    p_lessons.add_argument("--desc", action="store_true", help="Sort newest first")
    p_lessons.add_argument("--week", type=int, default=None)
    p_lessons.add_argument("--only-vod", action="store_true")

    p_detail = sub.add_parser("detail", help="Get lesson details and video views")
    p_detail.add_argument("lesson_id", type=int)
    p_detail.add_argument("--include-urls", action="store_true")

    p_dlv = sub.add_parser("download-video", help="Download video replay(s) for a lesson")
    p_dlv.add_argument("lesson_id", type=int)
    p_dlv.add_argument("--views", default="auto")
    p_dlv.add_argument("--audio-only", action="store_true")
    p_dlv.add_argument("--subdir", default="")
    p_dlv.add_argument("--output-dir", default="")
    p_dlv.add_argument("--on-conflict", choices=("skip", "overwrite", "rename"), default="skip")

    p_dlm = sub.add_parser("download-materials", help="Download subtitles, AI summary, and AI PPT slides")
    p_dlm.add_argument("lesson_id", type=int)
    p_dlm.add_argument("--no-subtitles", action="store_true")
    p_dlm.add_argument("--subtitle-formats", default="srt,txt")
    p_dlm.add_argument("--no-summary", action="store_true")
    p_dlm.add_argument("--no-ppt", action="store_true")
    p_dlm.add_argument("--subdir", default="")
    p_dlm.add_argument("--output-dir", default="")
    p_dlm.add_argument("--on-conflict", choices=("skip", "overwrite", "rename"), default="skip")

    p_dlc = sub.add_parser("download-course", help="Batch download replays and materials for a course")
    p_dlc.add_argument("tecl_id", type=int)
    p_dlc.add_argument("--lesson-id", type=int, action="append", dest="lesson_ids")
    p_dlc.add_argument("--week", type=int, default=None)
    p_dlc.add_argument("--date-from", default="")
    p_dlc.add_argument("--date-to", default="")
    p_dlc.add_argument("--limit", type=int, default=0)
    p_dlc.add_argument("--no-video", action="store_true")
    p_dlc.add_argument("--views", default="auto")
    p_dlc.add_argument("--audio-only", action="store_true")
    p_dlc.add_argument("--no-subtitles", action="store_true")
    p_dlc.add_argument("--no-summary", action="store_true")
    p_dlc.add_argument("--no-ppt", action="store_true")
    p_dlc.add_argument("--output-dir", default="")
    p_dlc.add_argument("--on-conflict", choices=("skip", "overwrite", "rename"), default="skip")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings()

    if args.command == "login":
        return _cmd_login(args, settings)
    if args.command == "auth" and args.auth_command == "import":
        return _cmd_auth_import(args, settings)
    if args.command == "config":
        print(render_client_config(args.client))
        return 0

    with FtnuaaClient(settings) as client:
        try:
            if args.command == "health":
                out: dict[str, Any] = {"ok": True, "local": client.token_manager.inspect_local_status()}
                if args.online:
                    out["online"] = {"ok": True, "user": client.get_current_user()}
                _print_json(out)
                return 0
            if args.command == "terms":
                terms = client.list_terms()
                _print_json({"count": len(terms), "terms": terms})
                return 0
            if args.command == "courses":
                courses = client.list_courses(
                    term_id=args.term_id,
                    keyword=args.keyword,
                    include_all_terms=args.all_terms,
                )
                _print_json({"count": len(courses), "courses": courses})
                return 0
            if args.command == "lessons":
                lessons = client.list_course_lessons(
                    args.tecl_id,
                    asc=not args.desc,
                    week=args.week,
                    only_with_vod=args.only_vod,
                )
                _print_json({"tecl_id": args.tecl_id, "count": len(lessons), "lessons": lessons})
                return 0
            if args.command == "detail":
                detail = client.get_lesson_detail(args.lesson_id, include_urls=args.include_urls)
                _print_json(detail)
                return 0
            if args.command == "download-video":
                _print_json(
                    download_lesson_video(
                        client,
                        args.lesson_id,
                        views=args.views,
                        audio_only=args.audio_only,
                        subdir=args.subdir,
                        output_dir=args.output_dir,
                        on_conflict=args.on_conflict,
                    )
                )
                return 0
            if args.command == "download-materials":
                _print_json(
                    download_lesson_materials(
                        client,
                        args.lesson_id,
                        include_subtitles=not args.no_subtitles,
                        subtitle_formats=args.subtitle_formats,
                        include_summary=not args.no_summary,
                        include_ppt=not args.no_ppt,
                        subdir=args.subdir,
                        output_dir=args.output_dir,
                        on_conflict=args.on_conflict,
                    )
                )
                return 0
            if args.command == "download-course":
                _print_json(
                    download_course_replays(
                        client,
                        args.tecl_id,
                        lesson_ids=args.lesson_ids,
                        week=args.week,
                        date_from=args.date_from,
                        date_to=args.date_to,
                        limit=args.limit,
                        include_video=not args.no_video,
                        views=args.views,
                        audio_only=args.audio_only,
                        include_subtitles=not args.no_subtitles,
                        include_summary=not args.no_summary,
                        include_ppt=not args.no_ppt,
                        output_dir=args.output_dir,
                        on_conflict=args.on_conflict,
                    )
                )
                return 0
        except Exception as exc:
            _print_json({"ok": False, "error_type": type(exc).__name__, "error": str(exc)})
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
