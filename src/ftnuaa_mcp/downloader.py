"""Resumable replay video and review material downloader for ftnuaa_mcp."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .client import (
    FtnuaaAPIError,
    FtnuaaClient,
    render_subtitles_srt,
    render_subtitles_text,
    render_summary_markdown,
)
from .config import resolve_target_dir, sanitize_name

_ZIP_MAGIC = b"PK\x03\x04"
_CHUNK_SIZE = 1024 * 1024

_AUTO_VIEW_PRIORITY = (5, 7, 1, 2, 6, 3, 4)
_VIEW_ALIASES: dict[str, tuple[int, ...]] = {
    "ppt": (5,),
    "screen": (5,),
    "slides": (5,),
    "composite": (7,),
    "synthesis": (7,),
    "merged": (7,),
    "whiteboard": (6,),
    "teacher": (1, 2),
    "teacher1": (1,),
    "teacher2": (2,),
    "student": (3, 4),
    "student1": (3,),
    "student2": (4,),
}


def select_views(available_views: list[dict[str, Any]], selector: str = "auto") -> list[dict[str, Any]]:
    """Select one or more video views using 'auto', 'all', view numbers, names, or aliases."""
    valid = [v for v in available_views if v.get("url")]
    if not valid:
        return []

    raw = (selector or "auto").strip().lower()
    if raw == "all":
        return list(valid)

    if raw == "auto":
        for pref in _AUTO_VIEW_PRIORITY:
            for v in valid:
                if int(v.get("view_num") or 0) == pref:
                    return [v]
        return [valid[0]]

    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    selected: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    def add_view(view: dict[str, Any]) -> None:
        key = id(view)
        if key not in seen_ids:
            seen_ids.add(key)
            selected.append(view)

    for tok in tokens:
        if tok.isdigit():
            target_num = int(tok)
            for v in valid:
                if int(v.get("view_num") or 0) == target_num:
                    add_view(v)
            continue
        if tok in _VIEW_ALIASES:
            matched_alias = False
            for target_num in _VIEW_ALIASES[tok]:
                for v in valid:
                    if int(v.get("view_num") or 0) == target_num:
                        add_view(v)
                        matched_alias = True
                        break
                if matched_alias:
                    break
            continue
        for v in valid:
            vname = str(v.get("view_name") or "").strip().lower()
            if tok == vname or tok in vname:
                add_view(v)
    return selected


def _resolve_conflict(dest_path: Path, on_conflict: str) -> tuple[Path, bool]:
    """Return (final_path, should_skip)."""
    mode = (on_conflict or "skip").strip().lower()
    if not dest_path.exists():
        return dest_path, False
    if mode == "skip":
        try:
            if dest_path.stat().st_size > 0:
                return dest_path, True
        except OSError:
            pass
        return dest_path, False
    if mode == "overwrite":
        return dest_path, False
    if mode == "rename":
        stem = dest_path.stem
        suffix = dest_path.suffix
        idx = 1
        while True:
            candidate = dest_path.with_name(f"{stem}_{idx}{suffix}")
            if not candidate.exists():
                return candidate, False
            idx += 1
    raise ValueError(f"Unsupported on_conflict policy: {on_conflict!r}. Use 'skip', 'overwrite', or 'rename'.")


def _extract_date_prefix(begin_time: str | None) -> str:
    if begin_time and len(begin_time) >= 10:
        return begin_time[:10]
    return "unknown_date"


def _format_mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}m{secs:02d}s"


def _is_hls_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith(".m3u8")


def stream_download_file(
    client: FtnuaaClient,
    url: str,
    dest_path: Path,
    *,
    on_conflict: str = "skip",
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Stream a file to disk with .part resumable Range support and atomic rename."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    final_path, should_skip = _resolve_conflict(dest_path, on_conflict)
    if should_skip:
        return {
            "path": str(final_path),
            "bytes": final_path.stat().st_size,
            "status": "skipped",
        }

    part_path = final_path.with_name(final_path.name + ".part")
    offset = 0
    if part_path.is_file():
        if (on_conflict or "skip").strip().lower() == "overwrite":
            part_path.unlink(missing_ok=True)
        else:
            offset = part_path.stat().st_size

    req_headers = {"User-Agent": client.settings.user_agent}
    if headers:
        req_headers.update(headers)
    if offset > 0:
        req_headers["Range"] = f"bytes={offset}-"

    expected_total: int | None = None
    with client.http.stream(
        "GET",
        url,
        headers=req_headers,
        timeout=client.settings.download_timeout,
    ) as resp:
        if resp.status_code == 416 and offset > 0:
            # Existing .part may already be complete or stale; restart cleanly.
            part_path.unlink(missing_ok=True)
            offset = 0
            req_headers.pop("Range", None)
            with client.http.stream(
                "GET",
                url,
                headers=req_headers,
                timeout=client.settings.download_timeout,
            ) as retry_resp:
                return _write_stream_response(retry_resp, part_path, final_path, append=False)
        if resp.status_code == 206 and offset > 0:
            cr = resp.headers.get("content-range") or ""
            if "/" in cr:
                total_str = cr.rsplit("/", 1)[-1].strip()
                if total_str.isdigit():
                    expected_total = int(total_str)
            return _write_stream_response(resp, part_path, final_path, append=True, expected_total=expected_total)
        if resp.status_code == 200:
            return _write_stream_response(resp, part_path, final_path, append=False)
        raise FtnuaaAPIError(f"Download failed HTTP {resp.status_code} for {urlparse(url).path}")


def _write_stream_response(
    resp: Any,
    part_path: Path,
    final_path: Path,
    *,
    append: bool,
    expected_total: int | None = None,
) -> dict[str, Any]:
    if resp.status_code not in (200, 206):
        raise FtnuaaAPIError(f"Unexpected HTTP {resp.status_code} while downloading {final_path.name}")

    content_len = resp.headers.get("content-length")
    if expected_total is None and not append and content_len and content_len.isdigit():
        expected_total = int(content_len)

    mode = "ab" if append else "wb"
    with open(part_path, mode) as fh:
        for chunk in resp.iter_bytes(chunk_size=_CHUNK_SIZE):
            if chunk:
                fh.write(chunk)

    written = part_path.stat().st_size
    if expected_total is not None and written != expected_total:
        raise FtnuaaAPIError(
            f"Incomplete download for {final_path.name}: got {written} bytes, expected {expected_total}"
        )

    os.replace(part_path, final_path)
    return {
        "path": str(final_path),
        "bytes": written,
        "status": "downloaded",
        "resumed": append,
    }


def _run_ffmpeg_to_file(
    url: str,
    dest_path: Path,
    *,
    user_agent: str,
    audio_only: bool,
    on_conflict: str,
) -> dict[str, Any]:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg is required for audio extraction or HLS (.m3u8) remuxing, but was not found on PATH.")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    final_path, should_skip = _resolve_conflict(dest_path, on_conflict)
    if should_skip:
        return {
            "path": str(final_path),
            "bytes": final_path.stat().st_size,
            "status": "skipped",
        }

    part_path = final_path.with_name(final_path.name + ".part")
    part_path.unlink(missing_ok=True)

    base_cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-user_agent",
        user_agent,
        "-i",
        url,
    ]
    fmt_flags = ["-f", "mp4"] if final_path.suffix.lower() in {".mp4", ".m4a"} else []

    if audio_only:
        attempts = [
            base_cmd + ["-vn", "-c:a", "copy"] + fmt_flags + [str(part_path)],
            base_cmd + ["-vn", "-c:a", "aac", "-b:a", "128k"] + fmt_flags + [str(part_path)],
        ]
    else:
        attempts = [base_cmd + ["-c", "copy", "-bsf:a", "aac_adtstoasc"] + fmt_flags + [str(part_path)]]

    last_err = ""
    for cmd in attempts:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0 and part_path.is_file() and part_path.stat().st_size > 0:
            os.replace(part_path, final_path)
            return {
                "path": str(final_path),
                "bytes": final_path.stat().st_size,
                "status": "downloaded",
            }
        last_err = (proc.stderr or proc.stdout or "").strip()
        part_path.unlink(missing_ok=True)

    raise FtnuaaAPIError(f"ffmpeg failed for {final_path.name}: {last_err[:400]}")


def _write_bytes_with_conflict(dest_path: Path, data: bytes, on_conflict: str) -> dict[str, Any]:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    final_path, should_skip = _resolve_conflict(dest_path, on_conflict)
    if should_skip:
        return {"path": str(final_path), "bytes": final_path.stat().st_size, "status": "skipped"}
    tmp_path = final_path.with_name(final_path.name + ".part")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, final_path)
    return {"path": str(final_path), "bytes": len(data), "status": "downloaded"}


def _decode_subtitle_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_subtitle_from_zip(raw_zip: bytes, fmt: str) -> str | None:
    target_ext = f".{fmt.lower()}"
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        if not names:
            return None
        chosen = next((n for n in names if n.lower().endswith(target_ext)), names[0])
        return _decode_subtitle_bytes(zf.read(chosen))


def download_lesson_video(
    client: FtnuaaClient,
    lesson_id: int,
    *,
    views: str = "auto",
    audio_only: bool = False,
    subdir: str = "",
    output_dir: str = "",
    on_conflict: str = "skip",
) -> dict[str, Any]:
    """Download one or more replay video views (or extracted .m4a audio) for a lesson."""
    target_dir = resolve_target_dir(client.settings.download_dir, subdir=subdir, output_dir=output_dir)
    detail = client.get_lesson_detail(lesson_id, include_urls=True)
    chosen = select_views(detail.get("views") or [], selector=views)
    if not chosen:
        raise FtnuaaAPIError(
            f"No downloadable video views matched selector={views!r} for lesson {lesson_id}. "
            f"Available: {[v.get('view_name') for v in (detail.get('views') or [])]}"
        )

    date_prefix = _extract_date_prefix(detail.get("begin_time"))
    section = detail.get("section")
    sec_part = f"第{section}节" if section is not None else "未知节次"
    subj = sanitize_name(str(detail.get("subj_name") or f"lesson_{lesson_id}"))
    ext = ".m4a" if audio_only else ".mp4"

    files: list[dict[str, Any]] = []
    for view in chosen:
        view_name = sanitize_name(str(view.get("view_name") or f"view{view.get('view_num')}"))
        filename = f"{date_prefix}_{sec_part}_{subj}_{view_name}_{lesson_id}{ext}"
        dest = target_dir / filename
        url = str(view["url"])
        if audio_only or _is_hls_url(url):
            result = _run_ffmpeg_to_file(
                url,
                dest,
                user_agent=client.settings.user_agent,
                audio_only=audio_only,
                on_conflict=on_conflict,
            )
        else:
            result = stream_download_file(client, url, dest, on_conflict=on_conflict)
        result["view_num"] = view.get("view_num")
        result["view_name"] = view.get("view_name")
        files.append(result)

    return {
        "lesson_id": lesson_id,
        "subj_name": detail.get("subj_name"),
        "target_dir": str(target_dir),
        "audio_only": audio_only,
        "files": files,
    }


def download_lesson_materials(
    client: FtnuaaClient,
    lesson_id: int,
    *,
    include_subtitles: bool = True,
    subtitle_formats: str = "srt,txt",
    include_summary: bool = True,
    include_ppt: bool = True,
    subdir: str = "",
    output_dir: str = "",
    on_conflict: str = "skip",
) -> dict[str, Any]:
    """Download subtitles (auto-extracted from ZIP), AI summary (.md + .docx), and AI PPT slides + OCR."""
    target_dir = resolve_target_dir(client.settings.download_dir, subdir=subdir, output_dir=output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    meta: dict[str, Any] = {"lesson_id": lesson_id}
    try:
        detail = client.get_lesson_detail(lesson_id, include_urls=False)
        meta.update(detail)
    except FtnuaaAPIError:
        pass

    results: dict[str, Any] = {
        "lesson_id": lesson_id,
        "subj_name": meta.get("subj_name"),
        "target_dir": str(target_dir),
        "subtitles": [],
        "summary": [],
        "ppt": {"available": False, "slide_count": 0, "downloaded": 0, "skipped": 0, "failed": 0, "dir": None},
    }

    # 1. Subtitles
    if include_subtitles:
        fmts = [f.strip().lower() for f in (subtitle_formats or "srt,txt").split(",") if f.strip()]
        cached_json_subs: dict[str, Any] | None = None
        for fmt in fmts:
            if fmt not in {"srt", "txt", "md"}:
                results["subtitles"].append({"format": fmt, "status": "skipped", "reason": "unsupported format"})
                continue
            dest = target_dir / f"subtitles.{fmt}"
            text_content: str | None = None
            source = "export"
            if fmt in {"srt", "txt"}:
                try:
                    raw, _hdrs = client.fetch_subtitle_export(lesson_id, fmt)
                    if raw.startswith(_ZIP_MAGIC):
                        text_content = _extract_subtitle_from_zip(raw, fmt)
                    elif raw and not raw.lstrip().startswith(b"{"):
                        text_content = _decode_subtitle_bytes(raw)
                except (FtnuaaAPIError, zipfile.BadZipFile):
                    text_content = None

            if not text_content:
                source = "json_fallback"
                if cached_json_subs is None:
                    try:
                        cached_json_subs = client.get_lesson_subtitles(lesson_id)
                    except FtnuaaAPIError:
                        cached_json_subs = {"segments": []}
                segs = cached_json_subs.get("segments") or []
                if segs:
                    if fmt == "srt":
                        text_content = render_subtitles_srt(segs)
                    elif fmt == "md":
                        title = meta.get("subj_name") or f"课程 {lesson_id}"
                        text_content = f"# {title} — 课堂逐字稿\n\n" + render_subtitles_text(segs, include_timestamps=True)
                    else:
                        text_content = render_subtitles_text(segs, include_timestamps=True)

            if text_content:
                info = _write_bytes_with_conflict(dest, text_content.encode("utf-8"), on_conflict)
                info["format"] = fmt
                info["source"] = source
                results["subtitles"].append(info)
            else:
                results["subtitles"].append({"format": fmt, "status": "unavailable"})

    # 2. AI Summary (.md + official .docx)
    if include_summary:
        try:
            summary = client.get_lesson_ai_summary(lesson_id)
        except FtnuaaAPIError as exc:
            summary = {"available": False, "error": str(exc)}
        if summary.get("available"):
            md_text = render_summary_markdown(summary, meta)
            md_info = _write_bytes_with_conflict(target_dir / "summary.md", md_text.encode("utf-8"), on_conflict)
            md_info["format"] = "md"
            results["summary"].append(md_info)

        try:
            docx_bytes, _hdrs = client.fetch_summary_docx(lesson_id)
            docx_info = _write_bytes_with_conflict(target_dir / "summary.docx", docx_bytes, on_conflict)
            docx_info["format"] = "docx"
            results["summary"].append(docx_info)
        except FtnuaaAPIError as exc:
            results["summary"].append({"format": "docx", "status": "unavailable", "reason": str(exc)})

    # 3. AI PPT slides (JPEG images directly from vodserver + OCR index)
    if include_ppt:
        try:
            ppt = client.get_lesson_ai_ppt(lesson_id, include_ocr=True)
        except FtnuaaAPIError:
            ppt = {"available": False, "slide_count": 0, "slides": []}
        slides = ppt.get("slides") or []
        if slides:
            ppt_dir = target_dir / "ppt_slides"
            ppt_dir.mkdir(parents=True, exist_ok=True)
            results["ppt"]["available"] = True
            results["ppt"]["slide_count"] = len(slides)
            results["ppt"]["dir"] = str(ppt_dir)

            ocr_lines = [f"# {meta.get('subj_name') or f'课程 {lesson_id}'} — AI PPT 索引 ({len(slides)} 页)", ""]
            for slide in slides:
                idx = int(slide.get("index") or 0)
                seek = float(slide.get("seek_seconds") or 0)
                ts_label = str(slide.get("timestamp") or "00:00:00")
                url = str(slide.get("image_url") or "")
                suffix = Path(urlparse(url).path).suffix.lower() or ".jpg"
                fname = f"{idx:03d}_{_format_mmss(seek)}{suffix}"
                dest = ppt_dir / fname
                if url:
                    try:
                        info = stream_download_file(client, url, dest, on_conflict=on_conflict)
                        if info["status"] == "downloaded":
                            results["ppt"]["downloaded"] += 1
                        else:
                            results["ppt"]["skipped"] += 1
                    except Exception:
                        results["ppt"]["failed"] += 1
                else:
                    results["ppt"]["failed"] += 1

                ocr_lines.append(f"## 第 {idx} 页 ({ts_label}) — `{fname}`")
                ocr_lines.append("")
                keywords = slide.get("keywords") or []
                if keywords:
                    ocr_lines.append(f"关键词: {', '.join(str(k) for k in keywords)}")
                    ocr_lines.append("")
                ocr_text = str(slide.get("ocr_text") or "").strip()
                if ocr_text:
                    ocr_lines.append(ocr_text)
                    ocr_lines.append("")

            idx_info = _write_bytes_with_conflict(
                ppt_dir / "slides_ocr.md",
                ("\n".join(ocr_lines).rstrip() + "\n").encode("utf-8"),
                on_conflict,
            )
            results["ppt"]["index_file"] = idx_info["path"]

    return results


def download_course_replays(
    client: FtnuaaClient,
    tecl_id: int,
    *,
    lesson_ids: list[int] | None = None,
    week: int | None = None,
    date_from: str = "",
    date_to: str = "",
    limit: int = 0,
    include_video: bool = True,
    views: str = "auto",
    audio_only: bool = False,
    include_subtitles: bool = True,
    include_summary: bool = True,
    include_ppt: bool = True,
    output_dir: str = "",
    on_conflict: str = "skip",
) -> dict[str, Any]:
    """Batch download replays and review materials for lessons in a teaching class."""
    root_dir = resolve_target_dir(client.settings.download_dir, output_dir=output_dir)
    lessons = client.list_course_lessons(tecl_id, asc=True, week=week)

    id_filter = {int(x) for x in lesson_ids} if lesson_ids else None
    d_from = date_from.strip()
    d_to = date_to.strip()

    filtered: list[dict[str, Any]] = []
    for lesson in lessons:
        lid = lesson.get("lesson_id")
        if id_filter is not None and (lid is None or int(lid) not in id_filter):
            continue
        date_str = _extract_date_prefix(lesson.get("begin_time"))
        if d_from and date_str < d_from:
            continue
        if d_to and date_str > d_to:
            continue
        filtered.append(lesson)

    if limit and limit > 0:
        filtered = filtered[:limit]

    subj_name = sanitize_name(str(filtered[0].get("subj_name") if filtered else f"course_{tecl_id}"))
    course_dir_name = f"{subj_name}_{tecl_id}"

    manifest: list[dict[str, Any]] = []
    succeeded = 0
    failed = 0
    for lesson in filtered:
        lid = int(lesson["lesson_id"])
        date_str = _extract_date_prefix(lesson.get("begin_time"))
        wk = lesson.get("week")
        sec = lesson.get("section")
        wk_part = f"第{wk}周" if wk is not None else "未知周"
        sec_part = f"第{sec}节" if sec is not None else "未知节次"
        lesson_subdir = f"{course_dir_name}/{date_str}_{wk_part}_{sec_part}_{lid}"

        entry: dict[str, Any] = {
            "lesson_id": lid,
            "begin_time": lesson.get("begin_time"),
            "week": wk,
            "section": sec,
            "dir": str(root_dir / lesson_subdir),
            "status": "ok",
            "errors": [],
        }
        if include_video:
            try:
                entry["video"] = download_lesson_video(
                    client,
                    lid,
                    views=views,
                    audio_only=audio_only,
                    subdir=lesson_subdir,
                    output_dir=str(root_dir),
                    on_conflict=on_conflict,
                )
            except Exception as exc:
                entry["errors"].append(f"video: {exc}")
                entry["status"] = "partial_or_failed"

        if include_subtitles or include_summary or include_ppt:
            try:
                entry["materials"] = download_lesson_materials(
                    client,
                    lid,
                    include_subtitles=include_subtitles,
                    include_summary=include_summary,
                    include_ppt=include_ppt,
                    subdir=lesson_subdir,
                    output_dir=str(root_dir),
                    on_conflict=on_conflict,
                )
            except Exception as exc:
                entry["errors"].append(f"materials: {exc}")
                entry["status"] = "partial_or_failed"

        if entry["errors"]:
            failed += 1
        else:
            succeeded += 1
        manifest.append(entry)

    return {
        "tecl_id": tecl_id,
        "course_dir": str(root_dir / course_dir_name),
        "matched_lessons": len(filtered),
        "succeeded": succeeded,
        "with_errors": failed,
        "lessons": manifest,
    }
