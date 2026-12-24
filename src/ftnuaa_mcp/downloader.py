"""Async resumable replay video and review material downloader for ftnuaa_mcp."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from .client import (
    FtnuaaClient,
    ProgressCallback,
    render_subtitles_srt,
    render_subtitles_text,
    render_summary_markdown,
)
from .config import resolve_target_dir, sanitize_name, validate_url
from .errors import (
    FFMPEG_MISSING,
    FILE_TOO_LARGE,
    HTTP_ERROR,
    INVALID_INPUT,
    NETWORK_ERROR,
    FtnuaaAntiBotError,
    FtnuaaAPIError,
    FtnuaaAuthError,
    FtnuaaError,
)
from .review import (
    ZIP_PREFIXES,
    decode_text_bytes,
    is_html_payload,
    is_meaningful_subtitle,
    is_valid_existing_subtitle,
    parse_slides_ocr_markdown,
    parse_srt_segments,
    parse_summary_markdown,
    parse_txt_segments,
    render_lecture_notes_markdown,
)

_CHUNK_SIZE = 1024 * 1024
_MAX_REDIRECTS = 3
_MAX_STREAM_RETRIES = 3
_PPT_CONCURRENCY = 4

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

def _is_zip_payload(data: bytes) -> bool:
    if not data:
        return False
    return data.startswith(ZIP_PREFIXES) or zipfile.is_zipfile(io.BytesIO(data))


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
    raise FtnuaaError(
        f"不支持的冲突策略: {on_conflict!r}，请使用 'skip'、'overwrite' 或 'rename'。",
        code=INVALID_INPUT,
    )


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


async def _write_stream_response(
    resp: httpx.Response,
    part_path: Path,
    final_path: Path,
    *,
    append: bool,
    offset: int,
    max_bytes: int,
    expected_total: int | None = None,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    if resp.status_code not in (200, 206):
        raise FtnuaaAPIError(
            f"Unexpected HTTP {resp.status_code} while downloading {final_path.name}",
            code=HTTP_ERROR,
            retryable=resp.status_code in (502, 503, 504),
        )

    content_len_hdr = resp.headers.get("content-length")
    content_len = int(content_len_hdr) if (content_len_hdr and content_len_hdr.isdigit()) else None

    if expected_total is None:
        if append and content_len is not None:
            expected_total = offset + content_len
        elif not append and content_len is not None:
            expected_total = content_len

    if expected_total is not None and expected_total > max_bytes:
        raise FtnuaaError(
            f"文件 {final_path.name} 大小 ({expected_total / (1024 * 1024):.1f} MB) 超过上限 ({max_bytes / (1024 * 1024):.0f} MB)。",
            code=FILE_TOO_LARGE,
            hint="如需下载超大视频，可调大 FTNUAA_MAX_FILE_MB。",
        )

    mode = "ab" if append else "wb"
    written = offset if append else 0
    checked_html = append  # only check leading bytes on fresh write
    last_reported = 0
    check_html_target = final_path.suffix.lower() not in {".html", ".htm"}

    def _open_part() -> Any:
        return open(part_path, mode)

    def _unlink_part() -> None:
        part_path.unlink(missing_ok=True)

    def _stat_part_size() -> int:
        return part_path.stat().st_size

    fh = await asyncio.to_thread(_open_part)
    try:
        async for chunk in resp.aiter_bytes(chunk_size=_CHUNK_SIZE):
            if not chunk:
                continue
            if not checked_html:
                checked_html = True
                if check_html_target and is_html_payload(chunk):
                    await asyncio.to_thread(fh.close)
                    fh = None
                    await asyncio.to_thread(_unlink_part)
                    raise FtnuaaAPIError(
                        f"下载 {final_path.name} 收到伪装的 HTML 页面而非媒体文件（链接可能已过期或触发拦截）。",
                        code=HTTP_ERROR,
                    )
            written += len(chunk)
            if written > max_bytes:
                await asyncio.to_thread(fh.close)
                fh = None
                await asyncio.to_thread(_unlink_part)
                raise FtnuaaError(
                    f"下载 {final_path.name} 超过体积上限 ({max_bytes / (1024 * 1024):.0f} MB)，已中止。",
                    code=FILE_TOO_LARGE,
                )
            await asyncio.to_thread(fh.write, chunk)
            if progress_cb is not None and expected_total and expected_total >= 10 * 1024 * 1024:
                if written - last_reported >= 5 * 1024 * 1024 or written >= expected_total:
                    last_reported = written
                    await progress_cb(
                        written,
                        expected_total,
                        f"下载 {final_path.name}: {written / (1024 * 1024):.1f}/{expected_total / (1024 * 1024):.1f} MB",
                    )
    finally:
        if fh is not None:
            await asyncio.to_thread(fh.close)

    actual = await asyncio.to_thread(_stat_part_size)
    if expected_total is not None and actual != expected_total:
        raise FtnuaaError(
            f"下载不完整 ({final_path.name}): 已写入 {actual} 字节，预期 {expected_total} 字节。",
            code=NETWORK_ERROR,
            retryable=True,
        )

    await asyncio.to_thread(os.replace, part_path, final_path)
    return {
        "path": str(final_path),
        "bytes": actual,
        "status": "downloaded",
        "resumed": append,
    }


async def stream_download_file(
    client: FtnuaaClient,
    url: str,
    dest_path: Path,
    *,
    on_conflict: str = "skip",
    headers: dict[str, str] | None = None,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Stream a file to disk with allowlist validation, .part Range resume, and retry."""
    current_url = validate_url(url, client.settings, allow_http_media=True)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    final_path, should_skip = _resolve_conflict(dest_path, on_conflict)
    if should_skip:
        return {
            "path": str(final_path),
            "bytes": final_path.stat().st_size,
            "status": "skipped",
        }

    part_path = final_path.with_name(final_path.name + ".part")
    if part_path.is_file() and (on_conflict or "skip").strip().lower() == "overwrite":
        part_path.unlink(missing_ok=True)

    http = client.get_http()
    max_bytes = client.settings.max_bytes
    attempt = 0

    while True:
        offset = part_path.stat().st_size if part_path.is_file() else 0
        req_headers = {"User-Agent": client.settings.user_agent}
        if headers:
            req_headers.update(headers)
        if offset > 0:
            req_headers["Range"] = f"bytes={offset}-"

        redirects_left = _MAX_REDIRECTS
        target_url = current_url
        try:
            while True:
                async with http.stream(
                    "GET",
                    target_url,
                    headers=req_headers,
                    timeout=client.settings.download_timeout,
                    follow_redirects=False,
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location") or ""
                        if not loc or redirects_left <= 0:
                            raise FtnuaaAPIError(
                                f"下载重定向无效或次数过多: {final_path.name}",
                                code=HTTP_ERROR,
                            )
                        next_url = validate_url(urljoin(target_url, loc), client.settings, allow_http_media=True)
                        cur_host = (urlparse(target_url).hostname or "").lower()
                        next_host = (urlparse(next_url).hostname or "").lower()
                        if next_host != cur_host:
                            for hdr_key in list(req_headers):
                                if hdr_key.lower() in {"jwt-token", "authorization", "cookie"}:
                                    req_headers.pop(hdr_key, None)
                        target_url = next_url
                        redirects_left -= 1
                        continue

                    if resp.status_code == 412:
                        raise FtnuaaAntiBotError(f"下载 {final_path.name} 触发 HTTP 412 反机器人校验。")

                    if resp.status_code == 416 and offset > 0:
                        part_path.unlink(missing_ok=True)
                        offset = 0
                        req_headers.pop("Range", None)
                        async with http.stream(
                            "GET",
                            target_url,
                            headers=req_headers,
                            timeout=client.settings.download_timeout,
                            follow_redirects=False,
                        ) as retry_resp:
                            return await _write_stream_response(
                                retry_resp,
                                part_path,
                                final_path,
                                append=False,
                                offset=0,
                                max_bytes=max_bytes,
                                progress_cb=progress_cb,
                            )

                    if resp.status_code == 206 and offset > 0:
                        expected_total: int | None = None
                        cr = resp.headers.get("content-range") or ""
                        if "/" in cr:
                            total_str = cr.rsplit("/", 1)[-1].strip()
                            if total_str.isdigit():
                                expected_total = int(total_str)
                        return await _write_stream_response(
                            resp,
                            part_path,
                            final_path,
                            append=True,
                            offset=offset,
                            max_bytes=max_bytes,
                            expected_total=expected_total,
                            progress_cb=progress_cb,
                        )

                    if resp.status_code == 200:
                        return await _write_stream_response(
                            resp,
                            part_path,
                            final_path,
                            append=False,
                            offset=0,
                            max_bytes=max_bytes,
                            progress_cb=progress_cb,
                        )

                    raise FtnuaaAPIError(
                        f"下载失败 HTTP {resp.status_code}: {urlparse(target_url).path}",
                        code=HTTP_ERROR,
                        retryable=resp.status_code in (502, 503, 504),
                    )
        except (httpx.TransportError, FtnuaaError) as exc:
            is_retryable_stream = isinstance(exc, httpx.TransportError) or (
                isinstance(exc, FtnuaaError) and exc.retryable and exc.code == NETWORK_ERROR
            )
            if is_retryable_stream and attempt < _MAX_STREAM_RETRIES:
                attempt += 1
                await asyncio.sleep(0.5 * attempt)
                continue
            if isinstance(exc, httpx.TransportError):
                raise FtnuaaError(
                    f"下载 {final_path.name} 网络中断: {type(exc).__name__}",
                    code=NETWORK_ERROR,
                    retryable=True,
                ) from exc
            raise


async def _run_ffmpeg_to_file(
    client: FtnuaaClient,
    url: str,
    dest_path: Path,
    *,
    audio_only: bool,
    on_conflict: str,
) -> dict[str, Any]:
    validated_url = validate_url(url, client.settings, allow_http_media=True)
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise FtnuaaError(
            "提取纯音频或转封装 HLS (.m3u8) 需要本机安装 ffmpeg，但未在 PATH 中找到。",
            code=FFMPEG_MISSING,
            hint="请先安装 ffmpeg 并确保可在命令行直接调用。",
        )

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

    base_args = [
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-protocol_whitelist",
        "http,https,tcp,tls,crypto",
        "-rw_timeout",
        "30000000",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "5",
        "-user_agent",
        client.settings.user_agent,
        "-i",
        validated_url,
    ]
    fmt_flags = ["-f", "mp4"] if final_path.suffix.lower() in {".mp4", ".m4a"} else []

    if audio_only:
        attempts = [
            base_args + ["-vn", "-c:a", "copy"] + fmt_flags + [str(part_path)],
            base_args + ["-vn", "-c:a", "aac", "-b:a", "128k"] + fmt_flags + [str(part_path)],
        ]
    else:
        attempts = [base_args + ["-c", "copy", "-bsf:a", "aac_adtstoasc"] + fmt_flags + [str(part_path)]]

    last_err = ""
    for args in attempts:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=client.settings.download_timeout,
            )
        except TimeoutError as exc:
            proc.kill()
            await proc.communicate()
            part_path.unlink(missing_ok=True)
            raise FtnuaaError(
                f"ffmpeg 处理 {final_path.name} 超时（>{client.settings.download_timeout}s）。",
                code=NETWORK_ERROR,
                retryable=True,
            ) from exc

        if proc.returncode == 0 and part_path.is_file() and part_path.stat().st_size > 0:
            os.replace(part_path, final_path)
            return {
                "path": str(final_path),
                "bytes": final_path.stat().st_size,
                "status": "downloaded",
            }
        last_err = (stderr_b or stdout_b).decode("utf-8", errors="replace").strip()
        part_path.unlink(missing_ok=True)

    raise FtnuaaAPIError(f"ffmpeg failed for {final_path.name}: {last_err[:400]}", code=HTTP_ERROR)


def _write_bytes_with_conflict(dest_path: Path, data: bytes, on_conflict: str) -> dict[str, Any]:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    final_path, should_skip = _resolve_conflict(dest_path, on_conflict)
    if should_skip:
        return {"path": str(final_path), "bytes": final_path.stat().st_size, "status": "skipped"}
    tmp_path = final_path.with_name(final_path.name + ".part")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, final_path)
    return {"path": str(final_path), "bytes": len(data), "status": "downloaded"}


def _extract_subtitle_from_zip(raw_zip: bytes, fmt: str) -> str | None:
    target_ext = f".{fmt.lower()}"
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        if not names:
            return None
        chosen = next((n for n in names if n.lower().endswith(target_ext)), names[0])
        text = decode_text_bytes(zf.read(chosen))
        return text if is_meaningful_subtitle(text) else None


def _safe_resource_filename(name: str, fallback: str) -> str:
    raw = str(name or "").strip() or fallback
    suffix = Path(raw).suffix
    if suffix and len(suffix) <= 16 and "/" not in suffix and "\\" not in suffix:
        stem = sanitize_name(raw[: -len(suffix)], fallback=fallback)
        safe_ext = "".join(ch for ch in suffix if ch.isalnum() or ch == ".")
        return f"{stem}{safe_ext}"
    return sanitize_name(raw, fallback=fallback)


async def download_course_resource(
    client: FtnuaaClient,
    tecl_id: int,
    resource_id: str,
    *,
    lesson_id: int | None = None,
    subdir: str = "",
    output_dir: str = "",
    on_conflict: str = "skip",
    allow_external_output_dir: bool = False,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Download a single course resource by resource_id (validated against list_course_resources)."""
    target_dir = resolve_target_dir(
        client.settings.download_dir,
        subdir=subdir,
        output_dir=output_dir,
        allow_external_output_dir=allow_external_output_dir,
    )
    listing = await client.list_course_resources(tecl_id, lesson_id=lesson_id, include_urls=True)
    target_rid = str(resource_id).strip()
    matched = next((r for r in (listing.get("resources") or []) if str(r.get("resource_id")) == target_rid), None)
    if matched is None:
        raise FtnuaaError(
            f"在教学班 {tecl_id} 中未找到 resource_id={target_rid!r} 的课程附件。",
            code=INVALID_INPUT,
            hint="请先调用 list_course_resources 获取有效的 resource_id。",
        )
    url = str(matched.get("url") or "").strip()
    if not url:
        raise FtnuaaAPIError(
            f"课程附件 {target_rid} 没有可用的下载链接。",
            code=HTTP_ERROR,
        )
    filename = _safe_resource_filename(str(matched.get("name") or ""), fallback=f"resource_{target_rid}")
    dest = target_dir / filename
    req_headers: dict[str, str] | None = None
    url_host = (urlparse(url).hostname or "").lower()
    base_host = (urlparse(client.settings.base_url).hostname or "").lower()
    if url_host and url_host == base_host:
        token = await client.token_manager.get_token(client.get_http())
        req_headers = {"jwt-token": token}

    dl_info = await stream_download_file(
        client,
        url,
        dest,
        on_conflict=on_conflict,
        headers=req_headers,
        progress_cb=progress_cb,
    )
    return {
        "tecl_id": tecl_id,
        "lesson_id": matched.get("lesson_id") if lesson_id is None else lesson_id,
        "resource_id": target_rid,
        "name": matched.get("name"),
        "target_dir": str(target_dir),
        **dl_info,
    }


async def download_lesson_video(
    client: FtnuaaClient,
    lesson_id: int,
    *,
    views: str = "auto",
    audio_only: bool = False,
    subdir: str = "",
    output_dir: str = "",
    on_conflict: str = "skip",
    allow_external_output_dir: bool = False,
    compact_filename: bool = False,
    detail: dict[str, Any] | None = None,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Download one or more replay video views (or extracted .m4a audio) for a lesson."""
    target_dir = resolve_target_dir(
        client.settings.download_dir,
        subdir=subdir,
        output_dir=output_dir,
        allow_external_output_dir=allow_external_output_dir,
    )
    if detail is None or not any(v.get("url") for v in (detail.get("views") or [])):
        detail = await client.get_lesson_detail(lesson_id, include_urls=True)

    chosen = select_views(detail.get("views") or [], selector=views)
    if not chosen:
        raise FtnuaaAPIError(
            f"课次 {lesson_id} 没有匹配视角 {views!r} 的可下载视频。可用视角: {[v.get('view_name') for v in (detail.get('views') or [])]}",
            code=INVALID_INPUT,
        )

    date_prefix = _extract_date_prefix(detail.get("begin_time"))
    section = detail.get("section")
    sec_part = f"第{section}节" if section is not None else "未知节次"
    subj = sanitize_name(str(detail.get("subj_name") or f"lesson_{lesson_id}"))
    ext = ".m4a" if audio_only else ".mp4"

    files: list[dict[str, Any]] = []
    total_views = len(chosen)
    for idx, view in enumerate(chosen, start=1):
        view_name = sanitize_name(str(view.get("view_name") or f"view{view.get('view_num')}"))
        if compact_filename:
            prefix = "audio" if audio_only else "video"
            filename = f"{prefix}_{view_name}{ext}"
        else:
            filename = f"{date_prefix}_{sec_part}_{subj}_{view_name}_{lesson_id}{ext}"
        dest = target_dir / filename
        url = str(view["url"])
        if progress_cb is not None:
            await progress_cb(idx, total_views, f"正在处理视角 {idx}/{total_views}: {view_name}")
        if audio_only or _is_hls_url(url):
            result = await _run_ffmpeg_to_file(
                client,
                url,
                dest,
                audio_only=audio_only,
                on_conflict=on_conflict,
            )
        else:
            result = await stream_download_file(
                client,
                url,
                dest,
                on_conflict=on_conflict,
                progress_cb=progress_cb,
            )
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


async def download_lesson_materials(
    client: FtnuaaClient,
    lesson_id: int,
    *,
    include_subtitles: bool = True,
    subtitle_formats: str = "srt,txt",
    include_summary: bool = True,
    include_ppt: bool = True,
    include_lecture_notes: bool = True,
    subdir: str = "",
    output_dir: str = "",
    on_conflict: str = "skip",
    allow_external_output_dir: bool = False,
    detail: dict[str, Any] | None = None,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Download subtitles (auto-extracting ZIP & rejecting empty shells), AI summary, AI PPT slides, and lecture notes."""
    target_dir = resolve_target_dir(
        client.settings.download_dir,
        subdir=subdir,
        output_dir=output_dir,
        allow_external_output_dir=allow_external_output_dir,
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    skip_mode = (on_conflict or "skip").strip().lower() == "skip"

    meta: dict[str, Any] = {"lesson_id": lesson_id}
    if detail is not None:
        meta.update(detail)
    else:
        try:
            fetched = await client.get_lesson_detail(lesson_id, include_urls=False)
            meta.update(fetched)
        except (FtnuaaAuthError, FtnuaaAntiBotError):
            raise
        except FtnuaaAPIError:
            pass

    ai_features = meta.get("ai_features") if isinstance(meta.get("ai_features"), dict) else {}

    loaded_summary: dict[str, Any] | None = None
    loaded_segments: list[dict[str, Any]] | None = None
    loaded_slides: list[dict[str, Any]] | None = None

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
        subs_disabled = ai_features.get("subtitles") is False

        for fmt in fmts:
            if fmt not in {"srt", "txt", "md"}:
                results["subtitles"].append({"format": fmt, "status": "skipped", "reason": "unsupported format"})
                continue
            dest = target_dir / f"subtitles.{fmt}"
            if skip_mode and is_valid_existing_subtitle(dest):
                results["subtitles"].append(
                    {
                        "path": str(dest),
                        "bytes": dest.stat().st_size,
                        "status": "skipped",
                        "format": fmt,
                        "source": "existing",
                    }
                )
                continue
            if subs_disabled:
                results["subtitles"].append({"format": fmt, "status": "unavailable", "reason": "ai_features.subtitles=false"})
                continue

            text_content: str | None = None
            source = "export"
            if fmt in {"srt", "txt"}:
                try:
                    raw, _hdrs = await client.fetch_subtitle_export(lesson_id, fmt)
                    if _is_zip_payload(raw):
                        text_content = _extract_subtitle_from_zip(raw, fmt)
                    elif raw and not raw.lstrip().startswith(b"{") and not is_html_payload(raw):
                        decoded = decode_text_bytes(raw)
                        if is_meaningful_subtitle(decoded):
                            text_content = decoded
                except (FtnuaaAuthError, FtnuaaAntiBotError):
                    raise
                except (FtnuaaAPIError, zipfile.BadZipFile):
                    text_content = None

            if not text_content:
                source = "json_fallback"
                if cached_json_subs is None:
                    try:
                        cached_json_subs = await client.get_lesson_subtitles(lesson_id)
                    except (FtnuaaAuthError, FtnuaaAntiBotError):
                        raise
                    except FtnuaaAPIError:
                        cached_json_subs = {"segments": []}
                segs = cached_json_subs.get("segments") or []
                if segs:
                    if loaded_segments is None:
                        loaded_segments = segs
                    if fmt == "srt":
                        candidate = render_subtitles_srt(segs)
                    elif fmt == "md":
                        title = meta.get("subj_name") or f"课程 {lesson_id}"
                        candidate = f"# {title} — 课堂逐字稿\n\n" + render_subtitles_text(segs, include_timestamps=True)
                    else:
                        candidate = render_subtitles_text(segs, include_timestamps=True)
                    if is_meaningful_subtitle(candidate):
                        text_content = candidate

            if text_content:
                # Overwrite previously corrupted empty-ZIP/stub file when skip_mode fell through
                write_policy = "overwrite" if (skip_mode and dest.exists() and not is_valid_existing_subtitle(dest)) else on_conflict
                info = await asyncio.to_thread(_write_bytes_with_conflict, dest, text_content.encode("utf-8"), write_policy)
                info["format"] = fmt
                info["source"] = source
                results["subtitles"].append(info)
            else:
                results["subtitles"].append({"format": fmt, "status": "unavailable"})

    # 2. AI Summary (.md + official .docx)
    if include_summary:
        md_dest = target_dir / "summary.md"
        docx_dest = target_dir / "summary.docx"
        need_md = not (skip_mode and md_dest.is_file() and md_dest.stat().st_size > 0)
        need_docx = not (skip_mode and docx_dest.is_file() and docx_dest.stat().st_size > 0)
        summary_disabled = ai_features.get("summary") is False

        if not need_md:
            results["summary"].append({"path": str(md_dest), "bytes": md_dest.stat().st_size, "status": "skipped", "format": "md"})
        elif summary_disabled:
            results["summary"].append({"format": "md", "status": "unavailable", "reason": "ai_features.summary=false"})
        else:
            try:
                summary = await client.get_lesson_ai_summary(lesson_id)
            except (FtnuaaAuthError, FtnuaaAntiBotError):
                raise
            except FtnuaaAPIError as exc:
                summary = {"available": False, "error": str(exc)}
            if summary.get("available"):
                loaded_summary = summary
                md_text = render_summary_markdown(summary, meta)
                md_info = await asyncio.to_thread(_write_bytes_with_conflict, md_dest, md_text.encode("utf-8"), on_conflict)
                md_info["format"] = "md"
                results["summary"].append(md_info)
            else:
                results["summary"].append({"format": "md", "status": "unavailable"})

        if not need_docx:
            results["summary"].append({"path": str(docx_dest), "bytes": docx_dest.stat().st_size, "status": "skipped", "format": "docx"})
        elif summary_disabled:
            results["summary"].append({"format": "docx", "status": "unavailable", "reason": "ai_features.summary=false"})
        else:
            try:
                docx_bytes, _hdrs = await client.fetch_summary_docx(lesson_id)
                docx_info = await asyncio.to_thread(_write_bytes_with_conflict, docx_dest, docx_bytes, on_conflict)
                docx_info["format"] = "docx"
                results["summary"].append(docx_info)
            except (FtnuaaAuthError, FtnuaaAntiBotError):
                raise
            except FtnuaaAPIError as exc:
                results["summary"].append({"format": "docx", "status": "unavailable", "reason": str(exc)})

    # 3. AI PPT slides (bounded concurrent JPEG downloads + deterministic OCR index)
    if include_ppt:
        if ai_features.get("ppt") is False:
            results["ppt"]["reason"] = "ai_features.ppt=false"
        else:
            try:
                ppt = await client.get_lesson_ai_ppt(lesson_id, include_ocr=True)
            except (FtnuaaAuthError, FtnuaaAntiBotError):
                raise
            except FtnuaaAPIError:
                ppt = {"available": False, "slide_count": 0, "slides": []}
            slides = ppt.get("slides") or []
            if slides:
                ppt_dir = target_dir / "ppt_slides"
                ppt_dir.mkdir(parents=True, exist_ok=True)
                results["ppt"]["available"] = True
                results["ppt"]["slide_count"] = len(slides)
                results["ppt"]["dir"] = str(ppt_dir)

                slide_items: list[dict[str, Any]] = []
                for slide in slides:
                    idx = int(slide.get("index") or 0)
                    seek = float(slide.get("seek_seconds") or 0)
                    ts_label = str(slide.get("timestamp") or "00:00:00")
                    url = str(slide.get("image_url") or "")
                    suffix = Path(urlparse(url).path).suffix.lower() or ".jpg"
                    fname = f"{idx:03d}_{_format_mmss(seek)}{suffix}"
                    slide_items.append(
                        {
                            "index": idx,
                            "seek_seconds": seek,
                            "timestamp": ts_label,
                            "url": url,
                            "filename": fname,
                            "dest": ppt_dir / fname,
                            "keywords": slide.get("keywords") or [],
                            "ocr_text": str(slide.get("ocr_text") or "").strip(),
                        }
                    )
                loaded_slides = slide_items

                total_slides = len(slide_items)
                sem = asyncio.Semaphore(_PPT_CONCURRENCY)
                done_slides = 0

                async def _dl_slide(item: dict[str, Any]) -> str:
                    nonlocal done_slides
                    async with sem:
                        try:
                            if not item["url"]:
                                return "failed"
                            try:
                                info = await stream_download_file(client, item["url"], item["dest"], on_conflict=on_conflict)
                                return "downloaded" if info["status"] == "downloaded" else "skipped"
                            except (FtnuaaAuthError, FtnuaaAntiBotError):
                                raise
                            except Exception:
                                return "failed"
                        finally:
                            done_slides += 1
                            if progress_cb is not None:
                                await progress_cb(done_slides, total_slides, f"下载 PPT 截图 {done_slides}/{total_slides}")

                tasks = [asyncio.create_task(_dl_slide(it)) for it in slide_items]
                try:
                    statuses = await asyncio.gather(*tasks)
                except BaseException:
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise

                for st in statuses:
                    results["ppt"][st] += 1

                ocr_lines = [f"# {meta.get('subj_name') or f'课程 {lesson_id}'} — AI PPT 索引 ({len(slide_items)} 页)", ""]
                for item in slide_items:
                    ocr_lines.append(f"## 第 {item['index']} 页 ({item['timestamp']}) — `{item['filename']}`")
                    ocr_lines.append("")
                    if item["keywords"]:
                        ocr_lines.append(f"关键词: {', '.join(str(k) for k in item['keywords'])}")
                        ocr_lines.append("")
                    if item["ocr_text"]:
                        ocr_lines.append(item["ocr_text"])
                        ocr_lines.append("")

                idx_info = await asyncio.to_thread(
                    _write_bytes_with_conflict,
                    ppt_dir / "slides_ocr.md",
                    ("\n".join(ocr_lines).rstrip() + "\n").encode("utf-8"),
                    on_conflict,
                )
                results["ppt"]["index_file"] = idx_info["path"]

    # 4. Structured lecture notes (local-only assembly, zero extra API calls)
    if include_lecture_notes:
        notes_dest = target_dir / "lecture_notes.md"
        notes_final, skip_notes = _resolve_conflict(notes_dest, on_conflict)
        if skip_notes:
            results["lecture_notes"] = {
                "path": str(notes_final),
                "bytes": notes_final.stat().st_size,
                "status": "skipped",
            }
        else:
            def _load_missing_local() -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
                s_obj = loaded_summary
                if s_obj is None:
                    sp = target_dir / "summary.md"
                    if sp.is_file() and sp.stat().st_size > 0:
                        parsed_s = parse_summary_markdown(decode_text_bytes(sp.read_bytes()))
                        if parsed_s.get("available"):
                            s_obj = parsed_s
                sl_obj = loaded_slides
                if sl_obj is None:
                    pp = target_dir / "ppt_slides" / "slides_ocr.md"
                    if pp.is_file() and pp.stat().st_size > 0:
                        parsed_sl = parse_slides_ocr_markdown(decode_text_bytes(pp.read_bytes()))
                        if parsed_sl:
                            sl_obj = parsed_sl
                sg_obj = loaded_segments
                if sg_obj is None:
                    srt_p = target_dir / "subtitles.srt"
                    txt_p = target_dir / "subtitles.txt"
                    if is_valid_existing_subtitle(srt_p):
                        parsed_sg = parse_srt_segments(decode_text_bytes(srt_p.read_bytes()))
                        if parsed_sg:
                            sg_obj = parsed_sg
                    elif is_valid_existing_subtitle(txt_p):
                        parsed_sg = parse_txt_segments(decode_text_bytes(txt_p.read_bytes()))
                        if parsed_sg:
                            sg_obj = parsed_sg
                return s_obj, sl_obj, sg_obj

            s_obj, sl_obj, sg_obj = await asyncio.to_thread(_load_missing_local)
            notes_md = render_lecture_notes_markdown(
                meta,
                summary=s_obj,
                slides=sl_obj,
                segments=sg_obj,
                ppt_rel_dir="ppt_slides",
            )
            if notes_md:
                results["lecture_notes"] = await asyncio.to_thread(
                    _write_bytes_with_conflict,
                    notes_dest,
                    notes_md.encode("utf-8"),
                    on_conflict,
                )
            else:
                results["lecture_notes"] = {"status": "unavailable"}

    return results


async def download_course_replays(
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
    include_lecture_notes: bool = True,
    include_resources: bool = False,
    subdir: str = "",
    output_dir: str = "",
    on_conflict: str = "skip",
    allow_external_output_dir: bool = False,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Batch download replays, review materials, and optional course resources for a teaching class."""
    root_dir = resolve_target_dir(
        client.settings.download_dir,
        subdir=subdir,
        output_dir=output_dir,
        allow_external_output_dir=allow_external_output_dir,
    )
    lessons = await client.list_course_lessons(tecl_id, asc=True, week=week)

    id_filter = {int(x) for x in lesson_ids} if lesson_ids else None
    d_from = date_from.strip()
    d_to = date_to.strip()

    filtered: list[dict[str, Any]] = []
    for lesson in lessons:
        lid = lesson.get("lesson_id")
        if id_filter is not None and (lid is None or int(lid) not in id_filter):
            continue
        date_str = _extract_date_prefix(lesson.get("begin_time"))
        if (d_from or d_to) and date_str == "unknown_date":
            continue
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
    total_lessons = len(filtered)

    for idx, lesson in enumerate(filtered, start=1):
        lid = int(lesson["lesson_id"])
        date_str = _extract_date_prefix(lesson.get("begin_time"))
        wk = lesson.get("week")
        sec = lesson.get("section")
        wk_part = f"第{wk}周" if wk is not None else "未知周"
        sec_part = f"第{sec}节" if sec is not None else "未知节次"
        lesson_subdir = f"{course_dir_name}/{date_str}_{wk_part}_{sec_part}_{lid}"

        if progress_cb is not None:
            await progress_cb(idx, total_lessons, f"正在处理课次 {idx}/{total_lessons}: {date_str} {sec_part} ({lid})")

        entry: dict[str, Any] = {
            "lesson_id": lid,
            "begin_time": lesson.get("begin_time"),
            "week": wk,
            "section": sec,
            "dir": str(root_dir / lesson_subdir),
            "status": "ok",
            "errors": [],
        }

        # Fetch lesson detail ONCE per lesson and reuse for video + materials.
        need_materials = include_subtitles or include_summary or include_ppt or include_lecture_notes
        lesson_detail: dict[str, Any] | None = None
        if include_video or need_materials:
            lesson_detail = await client.get_lesson_detail(lid, include_urls=include_video)
            if lesson_detail is not None and wk is not None and lesson_detail.get("week") is None:
                lesson_detail["week"] = wk

        if include_video:
            has_vod = bool(lesson.get("has_vod", True))
            available_views = (lesson_detail or {}).get("views") or []
            if not has_vod or not available_views:
                entry["video"] = {"lesson_id": lid, "status": "unavailable", "reason": "no_vod_views"}
            else:
                try:
                    entry["video"] = await download_lesson_video(
                        client,
                        lid,
                        views=views,
                        audio_only=audio_only,
                        subdir=lesson_subdir,
                        output_dir=str(root_dir),
                        on_conflict=on_conflict,
                        allow_external_output_dir=True,
                        compact_filename=True,
                        detail=lesson_detail,
                    )
                except (FtnuaaAuthError, FtnuaaAntiBotError):
                    raise
                except Exception as exc:
                    entry["errors"].append(f"video: {exc}")
                    entry["status"] = "partial_or_failed"

        if need_materials:
            try:
                entry["materials"] = await download_lesson_materials(
                    client,
                    lid,
                    include_subtitles=include_subtitles,
                    include_summary=include_summary,
                    include_ppt=include_ppt,
                    include_lecture_notes=include_lecture_notes,
                    subdir=lesson_subdir,
                    output_dir=str(root_dir),
                    on_conflict=on_conflict,
                    allow_external_output_dir=True,
                    detail=lesson_detail,
                )
            except (FtnuaaAuthError, FtnuaaAntiBotError):
                raise
            except Exception as exc:
                entry["errors"].append(f"materials: {exc}")
                entry["status"] = "partial_or_failed"

        if entry["errors"]:
            failed += 1
        else:
            succeeded += 1
        manifest.append(entry)

    result: dict[str, Any] = {
        "tecl_id": tecl_id,
        "course_dir": str(root_dir / course_dir_name),
        "matched_lessons": len(filtered),
        "succeeded": succeeded,
        "with_errors": failed,
        "lessons": manifest,
    }

    if include_resources:
        res_summary: dict[str, Any] = {"total": 0, "downloaded": 0, "skipped": 0, "failed": 0, "dir": str(root_dir / course_dir_name / "resources"), "items": []}
        try:
            listing = await client.list_course_resources(tecl_id, include_urls=True)
            items = listing.get("resources") or []
            res_summary["total"] = len(items)
            base_host = (urlparse(client.settings.base_url).hostname or "").lower()
            res_dir = root_dir / course_dir_name / "resources"
            for r_item in items:
                url = str(r_item.get("url") or "").strip()
                rid = str(r_item.get("resource_id") or "")
                if not url:
                    res_summary["failed"] += 1
                    res_summary["items"].append({"resource_id": rid, "name": r_item.get("name"), "status": "unavailable"})
                    continue
                fname = _safe_resource_filename(str(r_item.get("name") or ""), fallback=f"resource_{rid}")
                req_headers = None
                if (urlparse(url).hostname or "").lower() == base_host:
                    token = await client.token_manager.get_token(client.get_http())
                    req_headers = {"jwt-token": token}
                try:
                    info = await stream_download_file(client, url, res_dir / fname, on_conflict=on_conflict, headers=req_headers)
                    res_summary["downloaded" if info["status"] == "downloaded" else "skipped"] += 1
                    res_summary["items"].append({"resource_id": rid, "name": r_item.get("name"), **info})
                except (FtnuaaAuthError, FtnuaaAntiBotError):
                    raise
                except Exception as exc:
                    res_summary["failed"] += 1
                    res_summary["items"].append({"resource_id": rid, "name": r_item.get("name"), "status": "failed", "error": str(exc)})
        except (FtnuaaAuthError, FtnuaaAntiBotError):
            raise
        except Exception as exc:
            res_summary["error"] = str(exc)
        result["resources"] = res_summary

    return result
