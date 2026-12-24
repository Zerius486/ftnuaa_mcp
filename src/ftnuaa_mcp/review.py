"""Local-first course search, structured lecture notes, and outline export for ftnuaa_mcp."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any

from .client import (
    FtnuaaClient,
    ProgressCallback,
    _format_time_ranges,
    _render_mindmap_nodes,
    format_hms,
)
from .config import resolve_target_dir, sanitize_name
from .errors import (
    INVALID_INPUT,
    FtnuaaAntiBotError,
    FtnuaaAPIError,
    FtnuaaAuthError,
    FtnuaaError,
)

HTML_PREFIXES = (b"<!doctype", b"<html", b"<head", b"<body", b"<script")
TRIVIAL_SUBTITLE_STUBS = frozenset({"字幕", "概要", "无字幕", "暂无字幕"})
ZIP_PREFIXES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")

_VALID_SOURCES = frozenset({"subtitles", "summary", "ppt"})
_DEFAULT_CONCURRENCY = 4
_LESSON_DIR_RE = re.compile(r"^(.+?)_(\d+)$")
_WEEK_RE = re.compile(r"第(\d+)周")
_SECTION_RE = re.compile(r"第(\d+)节")
_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_SRT_RANGE_RE = re.compile(r"(\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)")
_TXT_SEG_RE = re.compile(r"^\[(\d{1,2}:\d{2}(?::\d{2})?)\]\s*(.+)$")
_SEC_HEAD_RE = re.compile(r"^###\s+(?:\d+\.\s+)?(.+?)(?:\s+\(([^()]+)\))?\s*$")
_SLIDE_HEAD_RE = re.compile(r"^##\s+第\s*(\d+)\s*页\s*\(([^)]+)\)(?:\s*[—-]+\s*`([^`]+)`)?\s*$")
_MINDMAP_LINE_RE = re.compile(r"^(\s*)-\s+(.+)$")
_RANGE_SPLIT_RE = re.compile(r"\s*[–—\-~]\s*")


def is_html_payload(data: bytes) -> bool:
    head = data[:256].lstrip().lower()
    return any(head.startswith(p) for p in HTML_PREFIXES)


def decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def is_meaningful_subtitle(text: str) -> bool:
    stripped = (text or "").strip()
    return bool(stripped) and stripped not in TRIVIAL_SUBTITLE_STUBS


def is_valid_existing_subtitle(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        head = path.read_bytes()[:512]
    except OSError:
        return False
    if head.startswith(ZIP_PREFIXES) or is_html_payload(head):
        return False
    if len(head) < 64:
        return is_meaningful_subtitle(decode_text_bytes(head))
    return True


def parse_hms_to_seconds(ts: str) -> float | None:
    raw = (ts or "").strip()
    if not raw:
        return None
    millis = 0.0
    if "," in raw:
        raw, ms_part = raw.split(",", 1)
        try:
            millis = int(ms_part.strip()[:3].ljust(3, "0")) / 1000.0
        except ValueError:
            return None
    elif "." in raw:
        raw, ms_part = raw.split(".", 1)
        try:
            millis = int(ms_part.strip()[:3].ljust(3, "0")) / 1000.0
        except ValueError:
            return None
    parts = raw.split(":")
    try:
        if len(parts) == 3:
            h, m, s = (int(p) for p in parts)
            return h * 3600 + m * 60 + s + millis
        if len(parts) == 2:
            m, s = (int(p) for p in parts)
            return m * 60 + s + millis
    except ValueError:
        return None
    return None


def parse_time_ranges_text(raw: str) -> list[dict[str, int]]:
    ranges: list[dict[str, int]] = []
    if not raw:
        return ranges
    for chunk in raw.split(","):
        piece = chunk.strip()
        if not piece:
            continue
        parts = _RANGE_SPLIT_RE.split(piece, maxsplit=1)
        s_sec = parse_hms_to_seconds(parts[0])
        if s_sec is None:
            continue
        e_sec = parse_hms_to_seconds(parts[1]) if len(parts) == 2 else s_sec
        if e_sec is None:
            e_sec = s_sec
        ranges.append({"bg": int(round(s_sec * 1000)), "ed": int(round(e_sec * 1000))})
    return ranges


def parse_srt_segments(text: str) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    if not text:
        return segments
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n{2,}", normalized.strip()):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        ts_idx = -1
        match = None
        for idx, line in enumerate(lines[:2]):
            m = _SRT_RANGE_RE.search(line)
            if m:
                ts_idx = idx
                match = m
                break
        if match is None:
            continue
        start_s = parse_hms_to_seconds(match.group(1))
        end_s = parse_hms_to_seconds(match.group(2))
        if start_s is None:
            continue
        if end_s is None:
            end_s = start_s
        body = " ".join(lines[ts_idx + 1 :]).strip()
        if not body:
            continue
        start_ms = int(round(start_s * 1000))
        end_ms = int(round(end_s * 1000))
        segments.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "start_time": format_hms(start_s),
                "end_time": format_hms(end_s),
                "text": body,
            }
        )
    return segments


def parse_txt_segments(text: str) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    if not text:
        return segments
    for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _TXT_SEG_RE.match(line)
        if not m:
            continue
        start_s = parse_hms_to_seconds(m.group(1))
        if start_s is None:
            continue
        body = m.group(2).strip()
        if not body:
            continue
        start_ms = int(round(start_s * 1000))
        segments.append(
            {
                "start_ms": start_ms,
                "end_ms": start_ms,
                "start_time": format_hms(start_s),
                "end_time": format_hms(start_s),
                "text": body,
            }
        )
    for idx in range(len(segments) - 1):
        if segments[idx + 1]["start_ms"] > segments[idx]["start_ms"]:
            segments[idx]["end_ms"] = segments[idx + 1]["start_ms"]
            segments[idx]["end_time"] = segments[idx + 1]["start_time"]
    return segments


def _parse_mindmap_lines(lines: list[str]) -> list[dict[str, Any]]:
    roots: list[dict[str, Any]] = []
    stack: list[tuple[int, dict[str, Any]]] = []
    for raw in lines:
        m = _MINDMAP_LINE_RE.match(raw)
        if not m:
            continue
        indent = len(m.group(1).expandtabs(2))
        label = m.group(2).strip()
        time_ranges: list[dict[str, int]] | None = None
        if label.endswith(")") and " (" in label:
            maybe_label, maybe_tr = label.rsplit(" (", 1)
            parsed_tr = parse_time_ranges_text(maybe_tr[:-1])
            if parsed_tr:
                label = maybe_label.strip()
                time_ranges = parsed_tr
        node: dict[str, Any] = {"label": label}
        if time_ranges:
            node["timeRanges"] = time_ranges
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if stack:
            stack[-1][1].setdefault("children", []).append(node)
        else:
            roots.append(node)
        stack.append((indent, node))
    return roots


def parse_summary_markdown(text: str) -> dict[str, Any]:
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    full_overview_lines: list[str] = []
    key_points: list[str] = []
    sections: list[dict[str, Any]] = []
    mindmap_lines: list[str] = []

    current_h2 = ""
    current_sec: dict[str, Any] | None = None
    current_sec_lines: list[str] = []

    def flush_section() -> None:
        nonlocal current_sec, current_sec_lines
        if current_sec is not None:
            current_sec["content"] = "\n".join(current_sec_lines).strip()
            sections.append(current_sec)
            current_sec = None
            current_sec_lines = []

    for line in normalized.splitlines():
        if line.startswith("## "):
            flush_section()
            current_h2 = line[3:].strip()
            continue
        if current_h2 == "总览":
            full_overview_lines.append(line)
        elif current_h2 == "核心要点":
            stripped = line.strip()
            if stripped.startswith("- "):
                key_points.append(stripped[2:].strip())
        elif current_h2 == "分段摘要":
            if line.startswith("### "):
                flush_section()
                m = _SEC_HEAD_RE.match(line.strip())
                if m:
                    heading = m.group(1).strip()
                    raw_tr = (m.group(2) or "").strip()
                    parsed_tr = parse_time_ranges_text(raw_tr)
                    current_sec = {
                        "overview": heading,
                        "content": "",
                        "time_ranges": parsed_tr if parsed_tr else ([raw_tr] if raw_tr else None),
                    }
                else:
                    current_sec = {"overview": line[4:].strip(), "content": "", "time_ranges": None}
            elif current_sec is not None:
                current_sec_lines.append(line)
        elif current_h2 == "思维导图":
            mindmap_lines.append(line)
    flush_section()

    nodes = _parse_mindmap_lines(mindmap_lines)
    full_overview = "\n".join(full_overview_lines).strip()
    available = bool(full_overview or key_points or sections or nodes)
    return {
        "available": available,
        "full_overview": full_overview,
        "key_points": key_points,
        "sections": sections,
        "mindmap": {"nodes": nodes} if nodes else None,
    }


def parse_slides_ocr_markdown(text: str) -> list[dict[str, Any]]:
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    slides: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    ocr_lines: list[str] = []

    def flush() -> None:
        nonlocal cur, ocr_lines
        if cur is not None:
            cur["ocr_text"] = "\n".join(ocr_lines).strip()
            slides.append(cur)
            cur = None
            ocr_lines = []

    for line in normalized.splitlines():
        if line.startswith("## "):
            m = _SLIDE_HEAD_RE.match(line.strip())
            if m:
                flush()
                idx = int(m.group(1))
                ts = m.group(2).strip()
                fname = (m.group(3) or "").strip()
                seek = parse_hms_to_seconds(ts) or 0.0
                cur = {
                    "index": idx,
                    "seek_seconds": seek,
                    "timestamp": format_hms(seek),
                    "filename": fname,
                    "keywords": [],
                    "ocr_text": "",
                }
                continue
        if cur is None:
            continue
        stripped = line.strip()
        if not cur["keywords"] and not any(ln.strip() for ln in ocr_lines) and stripped.startswith("关键词:"):
            raw_kw = stripped.split(":", 1)[1].strip()
            cur["keywords"] = [k.strip() for k in raw_kw.split(",") if k.strip()]
            ocr_lines = []
            continue
        ocr_lines.append(line)
    flush()
    return slides


def discover_local_course_lessons(download_dir: Path, tecl_id: int) -> dict[int, dict[str, Any]]:
    """Scan local download_dir for cached lessons belonging to tecl_id."""
    found: dict[int, dict[str, Any]] = {}
    root = Path(download_dir).expanduser()
    if not root.is_dir():
        return found

    suffix = f"_{tecl_id}"
    course_dirs: list[Path] = []
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return found

    for child in children:
        if not child.is_dir():
            continue
        if child.name == str(tecl_id) or child.name.endswith(suffix):
            course_dirs.append(child)

    for cdir in course_dirs:
        subj_name = cdir.name[: -len(suffix)] if cdir.name.endswith(suffix) else f"course_{tecl_id}"
        try:
            sub_items = sorted(cdir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for item in sub_items:
            if not item.is_dir():
                continue
            m = _LESSON_DIR_RE.match(item.name)
            if not m:
                continue
            lesson_id = int(m.group(2))
            date_m = _DATE_RE.match(item.name)
            week_m = _WEEK_RE.search(item.name)
            sec_m = _SECTION_RE.search(item.name)

            summary_path = item / "summary.md"
            sub_srt = item / "subtitles.srt"
            sub_txt = item / "subtitles.txt"
            sub_md = item / "subtitles.md"
            ppt_dir = item / "ppt_slides"
            ppt_index = ppt_dir / "slides_ocr.md"
            lecture_notes = item / "lecture_notes.md"

            has_summary = summary_path.is_file() and summary_path.stat().st_size > 0
            valid_srt = sub_srt if is_valid_existing_subtitle(sub_srt) else None
            valid_txt = sub_txt if is_valid_existing_subtitle(sub_txt) else None
            valid_md = sub_md if is_valid_existing_subtitle(sub_md) else None
            has_ppt = ppt_index.is_file() and ppt_index.stat().st_size > 0

            found[lesson_id] = {
                "lesson_id": lesson_id,
                "tecl_id": tecl_id,
                "subj_name": subj_name,
                "course_dir": str(cdir),
                "dir": str(item),
                "begin_time": date_m.group(1) if date_m else None,
                "week": int(week_m.group(1)) if week_m else None,
                "section": int(sec_m.group(1)) if sec_m else None,
                "summary_path": str(summary_path) if has_summary else None,
                "subtitle_srt_path": str(valid_srt) if valid_srt else None,
                "subtitle_txt_path": str(valid_txt) if valid_txt else None,
                "subtitle_md_path": str(valid_md) if valid_md else None,
                "ppt_dir": str(ppt_dir) if ppt_dir.is_dir() else None,
                "ppt_index_path": str(ppt_index) if has_ppt else None,
                "lecture_notes_path": str(lecture_notes) if lecture_notes.is_file() else None,
            }
    return found


def _read_local_segments(info: dict[str, Any]) -> list[dict[str, Any]]:
    srt_path = info.get("subtitle_srt_path")
    if srt_path:
        p = Path(srt_path)
        if is_valid_existing_subtitle(p):
            segs = parse_srt_segments(decode_text_bytes(p.read_bytes()))
            if segs:
                return segs
    txt_path = info.get("subtitle_txt_path")
    if txt_path:
        p = Path(txt_path)
        if is_valid_existing_subtitle(p):
            segs = parse_txt_segments(decode_text_bytes(p.read_bytes()))
            if segs:
                return segs
    return []


def _read_local_summary(info: dict[str, Any]) -> dict[str, Any] | None:
    sp = info.get("summary_path")
    if not sp:
        return None
    p = Path(sp)
    if not p.is_file() or p.stat().st_size == 0:
        return None
    parsed = parse_summary_markdown(decode_text_bytes(p.read_bytes()))
    return parsed if parsed.get("available") else None


def _read_local_slides(info: dict[str, Any]) -> list[dict[str, Any]]:
    pp = info.get("ppt_index_path")
    if not pp:
        return []
    p = Path(pp)
    if not p.is_file() or p.stat().st_size == 0:
        return []
    return parse_slides_ocr_markdown(decode_text_bytes(p.read_bytes()))


def _yaml_value(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        return "[" + ", ".join(_yaml_value(item) for item in val) + "]"
    s = str(val)
    if not s or any(ch in s for ch in (":", "#", "\n", "\r", '"', "'", "[", "]", "{", "}", ",")) or s.strip() != s:
        return json.dumps(s, ensure_ascii=False)
    return s


def _extract_time_windows(raw: Any) -> list[tuple[float, float]]:
    windows: list[tuple[float, float]] = []
    if not raw:
        return windows
    if isinstance(raw, str):
        raw = parse_time_ranges_text(raw)
    if not isinstance(raw, list):
        return windows
    for item in raw:
        if isinstance(item, dict):
            bg = item.get("bg")
            ed = item.get("ed")
            if bg is not None or ed is not None:
                s_val = float(bg) / 1000.0 if bg is not None else 0.0
                e_val = float(ed) / 1000.0 if ed is not None else s_val
            else:
                start = item.get("start") if item.get("start") is not None else item.get("startTime")
                end = item.get("end") if item.get("end") is not None else item.get("endTime")
                if start is None:
                    continue
                s_val = float(start)
                e_val = float(end) if end is not None else s_val
            if e_val < s_val:
                e_val = s_val
            windows.append((s_val, e_val))
        elif isinstance(item, str):
            for r in parse_time_ranges_text(item):
                windows.append((r["bg"] / 1000.0, r["ed"] / 1000.0))
    return windows


def _render_slide_block(slide: dict[str, Any], ppt_rel_dir: str) -> list[str]:
    idx = int(slide.get("index") or 0)
    ts_label = str(slide.get("timestamp") or format_hms(float(slide.get("seek_seconds") or 0)))
    fname = str(slide.get("filename") or "").strip()
    lines: list[str] = []
    if fname:
        rel = f"{ppt_rel_dir.rstrip('/')}/{fname}" if ppt_rel_dir else fname
        lines.append(f"![第 {idx} 页 ({ts_label})]({rel})")
    else:
        lines.append(f"#### PPT 第 {idx} 页 ({ts_label})")
    keywords = slide.get("keywords") or []
    if keywords:
        lines.append(f"> 关键词: {', '.join(str(k) for k in keywords)}")
    ocr_text = str(slide.get("ocr_text") or "").strip()
    if ocr_text:
        lines.append("")
        lines.append(ocr_text)
    lines.append("")
    return lines


def _render_transcript_details(segs: list[dict[str, Any]]) -> list[str]:
    if not segs:
        return []
    first_ts = str(segs[0].get("start_time") or format_hms(float(segs[0].get("start_ms") or 0) / 1000.0))
    last_ts = str(segs[-1].get("end_time") or segs[-1].get("start_time") or first_ts)
    lines = [
        f"<details><summary>课堂逐字稿（{len(segs)} 句，{first_ts}–{last_ts}）</summary>",
        "",
    ]
    for seg in segs:
        ts = str(seg.get("start_time") or format_hms(float(seg.get("start_ms") or 0) / 1000.0))
        text = str(seg.get("text") or "").strip()
        if text:
            lines.append(f"- `[{ts}]` {text}")
    lines.extend(["", "</details>", ""])
    return lines


def render_lecture_notes_markdown(
    meta: dict[str, Any],
    *,
    summary: dict[str, Any] | None = None,
    slides: list[dict[str, Any]] | None = None,
    segments: list[dict[str, Any]] | None = None,
    ppt_rel_dir: str = "ppt_slides",
) -> str:
    """Render structured lesson lecture notes with YAML frontmatter.

    Primary skeleton uses summary.sections time windows with embedded PPT slides
    and collapsible transcript blocks. Falls back to PPT intervals, then 10-minute
    transcript buckets. Returns empty string if all three inputs are empty.
    """
    summary = summary or {}
    slides_list = sorted(slides or [], key=lambda s: (float(s.get("seek_seconds") or 0), int(s.get("index") or 0)))
    segs_list = sorted(segments or [], key=lambda s: int(s.get("start_ms") or 0))

    full_overview = str(summary.get("full_overview") or "").strip()
    key_points = [str(p).strip() for p in (summary.get("key_points") or []) if str(p).strip()]
    sections = summary.get("sections") or []
    mindmap = summary.get("mindmap")
    nodes = mindmap.get("nodes") if isinstance(mindmap, dict) else None
    has_mindmap = isinstance(nodes, list) and bool(nodes)

    if not (full_overview or key_points or sections or has_mindmap or slides_list or segs_list):
        return ""

    course_name = str(meta.get("subj_name") or f"课程 {meta.get('lesson_id', '')}".strip())
    begin_time = str(meta.get("begin_time") or "")
    date_str = begin_time[:10] if len(begin_time) >= 10 else ""
    teachers = meta.get("teachers") or []
    if isinstance(teachers, str):
        teachers = [teachers] if teachers else []

    fm_lines = [
        "---",
        f"title: {_yaml_value(f'{course_name} 讲义')}",
        f"course: {_yaml_value(course_name)}",
        f"tecl_id: {_yaml_value(meta.get('tecl_id'))}",
        f"lesson_id: {_yaml_value(meta.get('lesson_id'))}",
        f"date: {_yaml_value(date_str or None)}",
        f"week: {_yaml_value(meta.get('week'))}",
        f"section: {_yaml_value(meta.get('section'))}",
        f"teachers: {_yaml_value(teachers)}",
        f"classroom: {_yaml_value(meta.get('classroom') or None)}",
        "generated_by: ftnuaa_mcp",
        "---",
        "",
    ]

    lines: list[str] = [*fm_lines, f"# {course_name} — 结构化讲义", ""]
    if begin_time:
        lines.append(f"- 上课时间: {begin_time}")
    if teachers:
        lines.append(f"- 教师: {'、'.join(str(t) for t in teachers if t)}")
    if meta.get("lesson_id"):
        lines.append(f"- 课次 ID: `{meta['lesson_id']}`")
    if begin_time or teachers or meta.get("lesson_id"):
        lines.append("")

    if full_overview:
        lines.extend(["## 总览", "", full_overview, ""])
    if key_points:
        lines.extend(["## 核心要点", ""])
        for pt in key_points:
            lines.append(f"- {pt}")
        lines.append("")

    if sections:
        lines.extend(["## 分段精讲", ""])
        sec_windows = [_extract_time_windows(sec.get("time_ranges")) for sec in sections]
        assigned_slides: list[list[dict[str, Any]]] = [[] for _ in sections]
        assigned_segs: list[list[dict[str, Any]]] = [[] for _ in sections]
        extra_slides: list[dict[str, Any]] = []
        extra_segs: list[dict[str, Any]] = []

        for slide in slides_list:
            seek = float(slide.get("seek_seconds") or 0)
            placed = False
            for s_idx, wins in enumerate(sec_windows):
                if any(start_s <= seek <= end_s for start_s, end_s in wins):
                    assigned_slides[s_idx].append(slide)
                    placed = True
                    break
            if not placed:
                extra_slides.append(slide)

        for seg in segs_list:
            sec_t = float(seg.get("start_ms") or 0) / 1000.0
            placed = False
            for s_idx, wins in enumerate(sec_windows):
                if any(start_s <= sec_t <= end_s for start_s, end_s in wins):
                    assigned_segs[s_idx].append(seg)
                    placed = True
                    break
            if not placed:
                extra_segs.append(seg)

        for idx, sec in enumerate(sections, start=1):
            heading = str(sec.get("overview") or f"段落 {idx}").strip()
            time_label = _format_time_ranges(sec.get("time_ranges"))
            if time_label:
                lines.append(f"### {idx}. {heading} ({time_label})")
            else:
                lines.append(f"### {idx}. {heading}")
            lines.append("")
            content = str(sec.get("content") or "").strip()
            if content:
                lines.append(content)
                lines.append("")
            for slide in assigned_slides[idx - 1]:
                lines.extend(_render_slide_block(slide, ppt_rel_dir))
            lines.extend(_render_transcript_details(assigned_segs[idx - 1]))

        if extra_slides or extra_segs:
            lines.extend(["## 其他补充片段", ""])
            for slide in extra_slides:
                lines.extend(_render_slide_block(slide, ppt_rel_dir))
            lines.extend(_render_transcript_details(extra_segs))

    elif slides_list:
        lines.extend(["## 按 PPT 时间轴", ""])
        first_seek = float(slides_list[0].get("seek_seconds") or 0)
        leading_segs = [s for s in segs_list if (float(s.get("start_ms") or 0) / 1000.0) < first_seek]
        if leading_segs:
            lines.extend([f"### 开场 (00:00:00–{format_hms(first_seek)})", ""])
            lines.extend(_render_transcript_details(leading_segs))

        for i, slide in enumerate(slides_list):
            start_s = float(slide.get("seek_seconds") or 0)
            end_s = float(slides_list[i + 1].get("seek_seconds") or 0) if i + 1 < len(slides_list) else None
            idx = int(slide.get("index") or (i + 1))
            ts_label = str(slide.get("timestamp") or format_hms(start_s))
            if end_s is not None and end_s > start_s:
                lines.append(f"### 第 {idx} 页 ({ts_label}–{format_hms(end_s)})")
                win_segs = [
                    s for s in segs_list if start_s <= (float(s.get("start_ms") or 0) / 1000.0) < end_s
                ]
            else:
                lines.append(f"### 第 {idx} 页 ({ts_label})")
                win_segs = [s for s in segs_list if (float(s.get("start_ms") or 0) / 1000.0) >= start_s]
            lines.append("")
            lines.extend(_render_slide_block(slide, ppt_rel_dir))
            lines.extend(_render_transcript_details(win_segs))

    elif segs_list:
        lines.extend(["## 按时间分段逐字稿", ""])
        buckets: dict[int, list[dict[str, Any]]] = {}
        for seg in segs_list:
            b_idx = int((float(seg.get("start_ms") or 0) / 1000.0) // 600)
            buckets.setdefault(b_idx, []).append(seg)
        for b_idx in sorted(buckets):
            start_s = b_idx * 600
            end_s = (b_idx + 1) * 600
            lines.append(f"### {format_hms(start_s)}–{format_hms(end_s)}")
            lines.append("")
            lines.extend(_render_transcript_details(buckets[b_idx]))

    if has_mindmap:
        lines.extend(["## 思维导图", ""])
        _render_mindmap_nodes(nodes, lines, depth=0)
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _matches_all_terms(text: str, terms: list[str]) -> bool:
    hay = (text or "").lower()
    return all(t in hay for t in terms)


def _extract_snippet(text: str, first_term: str, max_len: int = 180) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= max_len:
        return clean
    idx = clean.lower().find(first_term)
    if idx < 0:
        return clean[:max_len] + "…"
    half = max(20, (max_len - len(first_term)) // 2)
    start = max(0, idx - half)
    end = min(len(clean), start + max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


def _search_lesson_data(
    lesson_meta: dict[str, Any],
    terms: list[str],
    *,
    segments: list[dict[str, Any]] | None,
    segments_origin: str,
    summary: dict[str, Any] | None,
    summary_origin: str,
    slides: list[dict[str, Any]] | None,
    slides_origin: str,
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    base = {
        "lesson_id": lesson_meta.get("lesson_id"),
        "begin_time": lesson_meta.get("begin_time"),
        "week": lesson_meta.get("week"),
        "section": lesson_meta.get("section"),
    }
    first_term = terms[0]

    if segments:
        for idx, seg in enumerate(segments):
            txt = str(seg.get("text") or "").strip()
            if not _matches_all_terms(txt, terms):
                continue
            ctx_parts = []
            if idx > 0:
                ctx_parts.append(str(segments[idx - 1].get("text") or "").strip())
            ctx_parts.append(txt)
            if idx + 1 < len(segments):
                ctx_parts.append(str(segments[idx + 1].get("text") or "").strip())
            hits.append(
                {
                    **base,
                    "source": "subtitles",
                    "origin": segments_origin,
                    "timestamp": str(seg.get("start_time") or ""),
                    "snippet": _extract_snippet(txt, first_term),
                    "context": " ".join(p for p in ctx_parts if p),
                }
            )

    if summary and summary.get("available"):
        ov = str(summary.get("full_overview") or "").strip()
        if ov and _matches_all_terms(ov, terms):
            hits.append(
                {
                    **base,
                    "source": "summary",
                    "origin": summary_origin,
                    "timestamp": "",
                    "snippet": _extract_snippet(ov, first_term),
                    "context": "总览",
                }
            )
        for pt in summary.get("key_points") or []:
            pt_s = str(pt).strip()
            if pt_s and _matches_all_terms(pt_s, terms):
                hits.append(
                    {
                        **base,
                        "source": "summary",
                        "origin": summary_origin,
                        "timestamp": "",
                        "snippet": _extract_snippet(pt_s, first_term),
                        "context": "核心要点",
                    }
                )
        for sec in summary.get("sections") or []:
            heading = str(sec.get("overview") or "").strip()
            content = str(sec.get("content") or "").strip()
            combined = f"{heading} {content}".strip()
            if combined and _matches_all_terms(combined, terms):
                wins = _extract_time_windows(sec.get("time_ranges"))
                ts = format_hms(wins[0][0]) if wins else ""
                hits.append(
                    {
                        **base,
                        "source": "summary",
                        "origin": summary_origin,
                        "timestamp": ts,
                        "snippet": _extract_snippet(combined, first_term),
                        "context": heading or "分段摘要",
                    }
                )
        mindmap = summary.get("mindmap")
        nodes = mindmap.get("nodes") if isinstance(mindmap, dict) else None
        if isinstance(nodes, list):
            def walk(cur_nodes: list[Any]) -> None:
                for node in cur_nodes:
                    if not isinstance(node, dict):
                        continue
                    lbl = str(node.get("label") or "").strip()
                    if lbl and _matches_all_terms(lbl, terms):
                        wins = _extract_time_windows(node.get("timeRanges") or node.get("time_ranges"))
                        hits.append(
                            {
                                **base,
                                "source": "summary",
                                "origin": summary_origin,
                                "timestamp": format_hms(wins[0][0]) if wins else "",
                                "snippet": _extract_snippet(lbl, first_term),
                                "context": "思维导图",
                            }
                        )
                    children = node.get("children")
                    if isinstance(children, list):
                        walk(children)

            walk(nodes)

    if slides:
        for slide in slides:
            kws = " ".join(str(k) for k in (slide.get("keywords") or []))
            ocr = str(slide.get("ocr_text") or "").strip()
            combined = f"{kws} {ocr}".strip()
            if combined and _matches_all_terms(combined, terms):
                hits.append(
                    {
                        **base,
                        "source": "ppt",
                        "origin": slides_origin,
                        "timestamp": str(slide.get("timestamp") or format_hms(float(slide.get("seek_seconds") or 0))),
                        "snippet": _extract_snippet(combined, first_term),
                        "context": f"PPT 第 {slide.get('index', '?')} 页",
                    }
                )

    return hits


def _atomic_write_text(dest_path: Path, text: str, on_conflict: str) -> dict[str, Any]:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    mode = (on_conflict or "overwrite").strip().lower()
    final_path = dest_path
    if dest_path.exists():
        if mode == "skip":
            try:
                if dest_path.stat().st_size > 0:
                    return {
                        "path": str(dest_path),
                        "bytes": dest_path.stat().st_size,
                        "status": "skipped",
                    }
            except OSError:
                pass
        elif mode == "rename":
            idx = 1
            while True:
                cand = dest_path.with_name(f"{dest_path.stem}_{idx}{dest_path.suffix}")
                if not cand.exists():
                    final_path = cand
                    break
                idx += 1
        elif mode != "overwrite":
            raise FtnuaaError(
                f"不支持的冲突策略: {on_conflict!r}，请使用 'skip'、'overwrite' 或 'rename'。",
                code=INVALID_INPUT,
            )
    data = text.encode("utf-8")
    tmp_path = final_path.with_name(final_path.name + ".part")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, final_path)
    return {
        "path": str(final_path),
        "bytes": len(data),
        "status": "written",
    }


def _parse_sources(raw: str) -> set[str]:
    selected = {item.strip().lower() for item in (raw or "").split(",") if item.strip()}
    valid = selected & _VALID_SOURCES
    if not valid:
        raise FtnuaaError(
            f"sources 无有效值: {raw!r}。可选: subtitles, summary, ppt",
            code=INVALID_INPUT,
        )
    return valid


async def search_course_content(
    client: FtnuaaClient,
    tecl_id: int,
    query: str,
    *,
    sources: str = "subtitles,summary,ppt",
    week: int | None = None,
    max_results: int = 30,
    local_only: bool = False,
    max_online_lessons: int = 30,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Search course subtitles, AI summaries, and PPT OCR local-first with bounded online fallback."""
    clean_query = (query or "").strip()
    if not clean_query:
        raise FtnuaaError("query 不能为空。", code=INVALID_INPUT)
    terms = [t.lower() for t in clean_query.split() if t]
    wanted_sources = _parse_sources(sources)
    cap = max(1, int(max_results))
    online_cap = max(0, int(max_online_lessons))

    local_map = await asyncio.to_thread(discover_local_course_lessons, client.settings.download_dir, tecl_id)

    if local_only:
        lessons = [
            info
            for info in local_map.values()
            if week is None or info.get("week") == week
        ]
        lessons.sort(
            key=lambda x: (
                str(x.get("begin_time") or "9999-99-99"),
                int(x.get("section") or 0),
                int(x.get("lesson_id") or 0),
            )
        )
    else:
        lessons = await client.list_course_lessons(tecl_id, asc=True, week=week)

    # First pass: inspect local files for every lesson
    lesson_payloads: list[dict[str, Any]] = []
    need_online: list[dict[str, Any]] = []

    for lesson in lessons:
        lid = int(lesson["lesson_id"])
        local_info = local_map.get(lid)
        entry: dict[str, Any] = {
            "meta": lesson,
            "segments": None,
            "segments_origin": "local",
            "summary": None,
            "summary_origin": "local",
            "slides": None,
            "slides_origin": "local",
            "missing": set(),
        }
        if local_info:
            if "subtitles" in wanted_sources:
                segs = await asyncio.to_thread(_read_local_segments, local_info)
                if segs:
                    entry["segments"] = segs
                else:
                    entry["missing"].add("subtitles")
            if "summary" in wanted_sources:
                summ = await asyncio.to_thread(_read_local_summary, local_info)
                if summ:
                    entry["summary"] = summ
                else:
                    entry["missing"].add("summary")
            if "ppt" in wanted_sources:
                sls = await asyncio.to_thread(_read_local_slides, local_info)
                if sls:
                    entry["slides"] = sls
                else:
                    entry["missing"].add("ppt")
        else:
            entry["missing"] = set(wanted_sources)

        lesson_payloads.append(entry)
        if not local_only and entry["missing"]:
            need_online.append(entry)

    online_lessons_fetched = 0
    online_skipped = 0
    if not local_only and need_online:
        to_fetch = need_online[:online_cap] if online_cap > 0 else []
        online_skipped = len(need_online) - len(to_fetch)
        sem = asyncio.Semaphore(_DEFAULT_CONCURRENCY)
        done_count = 0
        total_online = len(to_fetch)

        async def fetch_one(item: dict[str, Any]) -> None:
            nonlocal done_count, online_lessons_fetched
            lid = int(item["meta"]["lesson_id"])
            missing = item["missing"]
            async with sem:
                try:
                    if "subtitles" in missing and item["meta"].get("has_subtitles", True):
                        try:
                            res = await client.get_lesson_subtitles(lid, keyword="")
                            item["segments"] = res.get("segments") or []
                            item["segments_origin"] = "online"
                        except (FtnuaaAuthError, FtnuaaAntiBotError):
                            raise
                        except FtnuaaAPIError:
                            item["segments"] = []
                    if "summary" in missing:
                        try:
                            res = await client.get_lesson_ai_summary(lid)
                            item["summary"] = res if res.get("available") else None
                            item["summary_origin"] = "online"
                        except (FtnuaaAuthError, FtnuaaAntiBotError):
                            raise
                        except FtnuaaAPIError:
                            item["summary"] = None
                    if "ppt" in missing and item["meta"].get("has_ai_ppt", True):
                        try:
                            res = await client.get_lesson_ai_ppt(lid, include_ocr=True)
                            item["slides"] = res.get("slides") or []
                            item["slides_origin"] = "online"
                        except (FtnuaaAuthError, FtnuaaAntiBotError):
                            raise
                        except FtnuaaAPIError:
                            item["slides"] = []
                    online_lessons_fetched += 1
                finally:
                    done_count += 1
                    if progress_cb is not None:
                        await progress_cb(done_count, total_online, f"检索在线课次 {done_count}/{total_online} ({lid})")

        tasks = [asyncio.create_task(fetch_one(it)) for it in to_fetch]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    all_hits: list[dict[str, Any]] = []
    for item in lesson_payloads:
        all_hits.extend(
            _search_lesson_data(
                item["meta"],
                terms,
                segments=item["segments"],
                segments_origin=item["segments_origin"],
                summary=item["summary"],
                summary_origin=item["summary_origin"],
                slides=item["slides"],
                slides_origin=item["slides_origin"],
            )
        )

    total_hits = len(all_hits)
    trimmed = all_hits[:cap]
    local_hits = sum(1 for h in trimmed if h["origin"] == "local")
    online_hits = sum(1 for h in trimmed if h["origin"] == "online")
    return {
        "tecl_id": tecl_id,
        "query": clean_query,
        "sources": sorted(wanted_sources),
        "local_only": local_only,
        "lessons_scanned": len(lesson_payloads),
        "online_lessons_fetched": online_lessons_fetched,
        "online_lessons_skipped_by_limit": online_skipped,
        "total_hits": total_hits,
        "truncated": total_hits > cap,
        "local_hits": local_hits,
        "online_hits": online_hits,
        "hits": trimmed,
    }


async def export_course_outline(
    client: FtnuaaClient,
    tecl_id: int,
    *,
    week_from: int | None = None,
    week_to: int | None = None,
    local_only: bool = False,
    subdir: str = "",
    output_dir: str = "",
    on_conflict: str = "overwrite",
    allow_external_output_dir: bool = False,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Aggregate weekly AI summaries into a single course_outline.md with YAML frontmatter."""
    if week_from is not None and week_to is not None and week_to < week_from:
        raise FtnuaaError(
            f"周次范围无效：week_to ({week_to}) 小于 week_from ({week_from})。",
            code=INVALID_INPUT,
        )

    local_map = await asyncio.to_thread(discover_local_course_lessons, client.settings.download_dir, tecl_id)

    if local_only:
        lessons = list(local_map.values())
        lessons.sort(
            key=lambda x: (
                int(x.get("week") or 9999),
                str(x.get("begin_time") or "9999-99-99"),
                int(x.get("section") or 0),
                int(x.get("lesson_id") or 0),
            )
        )
    else:
        lessons = await client.list_course_lessons(tecl_id, asc=True)

    filtered: list[dict[str, Any]] = []
    for lesson in lessons:
        wk = lesson.get("week")
        if week_from is not None:
            if wk is None or int(wk) < week_from:
                continue
        if week_to is not None:
            if wk is None or int(wk) > week_to:
                continue
        filtered.append(lesson)

    subj_name = sanitize_name(
        str(
            (filtered[0].get("subj_name") if filtered else None)
            or (next(iter(local_map.values())).get("subj_name") if local_map else None)
            or f"course_{tecl_id}"
        )
    )
    if subdir or output_dir:
        target_dir = resolve_target_dir(
            client.settings.download_dir,
            subdir=subdir,
            output_dir=output_dir,
            allow_external_output_dir=allow_external_output_dir,
        )
    else:
        target_dir = resolve_target_dir(
            client.settings.download_dir,
            subdir=f"{subj_name}_{tecl_id}",
            allow_external_output_dir=False,
        )

    summaries_by_id: dict[int, dict[str, Any] | None] = {}
    local_count = 0
    online_count = 0
    to_fetch: list[dict[str, Any]] = []

    for lesson in filtered:
        lid = int(lesson["lesson_id"])
        linfo = local_map.get(lid)
        local_sum = await asyncio.to_thread(_read_local_summary, linfo) if linfo else None
        if local_sum:
            summaries_by_id[lid] = local_sum
            local_count += 1
        elif not local_only:
            to_fetch.append(lesson)
        else:
            summaries_by_id[lid] = None

    if to_fetch:
        sem = asyncio.Semaphore(_DEFAULT_CONCURRENCY)
        done = 0
        total_fetch = len(to_fetch)

        async def fetch_summary(lesson: dict[str, Any]) -> None:
            nonlocal done, online_count
            lid = int(lesson["lesson_id"])
            async with sem:
                try:
                    summ = await client.get_lesson_ai_summary(lid)
                    if summ.get("available"):
                        summaries_by_id[lid] = summ
                        online_count += 1
                    else:
                        summaries_by_id[lid] = None
                except (FtnuaaAuthError, FtnuaaAntiBotError):
                    raise
                except FtnuaaAPIError:
                    summaries_by_id[lid] = None
                finally:
                    done += 1
                    if progress_cb is not None:
                        await progress_cb(done, total_fetch, f"拉取课程概要 {done}/{total_fetch} ({lid})")

        tasks = [asyncio.create_task(fetch_summary(ls)) for ls in to_fetch]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    with_summary = sum(1 for s in summaries_by_id.values() if s and s.get("available"))
    missing_summary = len(filtered) - with_summary

    by_week: dict[int | None, list[dict[str, Any]]] = {}
    for lesson in filtered:
        wk_raw = lesson.get("week")
        wk_key = int(wk_raw) if wk_raw is not None else None
        by_week.setdefault(wk_key, []).append(lesson)

    week_keys = sorted(by_week.keys(), key=lambda w: (w is None, w or 0))
    outline_lines = [
        "---",
        f"title: {_yaml_value(f'{subj_name} 课程大纲')}",
        f"course: {_yaml_value(subj_name)}",
        f"tecl_id: {_yaml_value(tecl_id)}",
        f"lesson_count: {len(filtered)}",
        f"with_summary: {with_summary}",
        f"missing_summary: {missing_summary}",
        f"week_from: {_yaml_value(week_from)}",
        f"week_to: {_yaml_value(week_to)}",
        "generated_by: ftnuaa_mcp",
        "---",
        "",
        f"# {subj_name} — 整课复习大纲",
        "",
        f"- 教学班 ID: `{tecl_id}` | 课次: {len(filtered)} | 含 AI 概要: {with_summary} | 缺失: {missing_summary}",
        "",
    ]

    if not filtered:
        outline_lines.append("_未匹配到符合条件的课次。_\n")
    else:
        for wk_key in week_keys:
            wk_heading = f"## 第 {wk_key} 周" if wk_key is not None else "## 未知周次"
            outline_lines.extend([wk_heading, ""])
            for lesson in by_week[wk_key]:
                lid = int(lesson["lesson_id"])
                dt = str(lesson.get("begin_time") or "")[:10]
                sec = lesson.get("section")
                sec_lbl = f"第{sec}节" if sec is not None else "未知节次"
                title_parts = [p for p in (dt, sec_lbl) if p]
                outline_lines.extend([f"### {' '.join(title_parts)} (`{lid}`)", ""])
                summ = summaries_by_id.get(lid)
                if not summ or not summ.get("available"):
                    outline_lines.extend(["_暂无 AI 概要_", ""])
                    continue
                ov = str(summ.get("full_overview") or "").strip()
                if ov:
                    outline_lines.extend([ov, ""])
                kps = [str(p).strip() for p in (summ.get("key_points") or []) if str(p).strip()]
                if kps:
                    outline_lines.append("**核心要点**")
                    for kp in kps:
                        outline_lines.append(f"- {kp}")
                    outline_lines.append("")
                secs = summ.get("sections") or []
                if secs:
                    outline_lines.append("**分段索引**")
                    for idx, sc in enumerate(secs, start=1):
                        sc_h = str(sc.get("overview") or f"段落 {idx}").strip()
                        sc_t = _format_time_ranges(sc.get("time_ranges"))
                        if sc_t:
                            outline_lines.append(f"- {idx}. {sc_h} ({sc_t})")
                        else:
                            outline_lines.append(f"- {idx}. {sc_h}")
                    outline_lines.append("")
                mindmap = summ.get("mindmap")
                nodes = mindmap.get("nodes") if isinstance(mindmap, dict) else None
                if isinstance(nodes, list) and nodes:
                    outline_lines.append("**思维导图**")
                    _render_mindmap_nodes(nodes, outline_lines, depth=0)
                    outline_lines.append("")

    outline_md = "\n".join(outline_lines).rstrip() + "\n"
    dest = target_dir / "course_outline.md"
    write_info = await asyncio.to_thread(_atomic_write_text, dest, outline_md, on_conflict)
    return {
        "tecl_id": tecl_id,
        "course_name": subj_name,
        "path": write_info["path"],
        "bytes": write_info["bytes"],
        "status": write_info["status"],
        "matched_lessons": len(filtered),
        "with_summary": with_summary,
        "missing_summary": missing_summary,
        "local_summaries": local_count,
        "online_summaries": online_count,
        "preview": outline_md[:800],
    }
