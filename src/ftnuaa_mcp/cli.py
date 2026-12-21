"""Lightweight CLI wrapper for ftnuaa_mcp."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .client import FtnuaaClient
from .config import load_settings
from .downloader import download_course_replays, download_lesson_materials, download_lesson_video


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ftnuaa-cli", description="NUAA Feitian Cloud Classroom CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_health = sub.add_parser("health", help="Inspect local credentials and optionally test online login")
    p_health.add_argument("--online", action="store_true", help="Call /v1/currentuser to verify session")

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
