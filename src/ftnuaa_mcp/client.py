"""Strictly read-only async HTTP client for NUAA Feitian Cloud Classroom APIs."""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from .auth import TokenManager
from .config import Settings, validate_url
from .errors import (
    AUTH_EXPIRED,
    HTTP_ERROR,
    INVALID_INPUT,
    NETWORK_ERROR,
    PARSE_FAILED,
    UNSAFE_OPERATION,
    FtnuaaAntiBotError,
    FtnuaaAPIError,
    FtnuaaAuthError,
    FtnuaaError,
)

VIEW_NUM_NAMES: dict[int, str] = {
    1: "教师1",
    2: "教师2",
    3: "学生1",
    4: "学生2",
    5: "PPT",
    6: "电子白板",
    7: "合成通道",
}

_ZIP_MAGIC = b"PK\x03\x04"

# Only explicitly audited read-only POST endpoints are permitted.
_READONLY_POST_PATHS = frozenset(
    {
        "/v1/course/ai/getAiFunctionShow",
        "/v1/resource/upload/list",
        "/v1/course/ai/course/subtitle/export",
    }
)

_RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})
_MAX_TRANSIENT_RETRIES = 2

ProgressCallback = Callable[[int, int, str], Awaitable[None]]


def format_ms_timestamp(ms: int | float | None) -> str | None:
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(float(ms) / 1000.0, tz=UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return None


def format_hms(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_srt_time(ms: int | float) -> str:
    total_ms = max(0, int(round(ms)))
    secs, millis = divmod(total_ms, 1000)
    hours, rem = divmod(secs, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def render_subtitles_srt(segments: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    seq = 1
    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        start = format_srt_time(seg.get("start_ms", 0))
        end = format_srt_time(seg.get("end_ms", seg.get("start_ms", 0)))
        blocks.append(f"{seq}\n{start} --> {end}\n{text}")
        seq += 1
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def render_subtitles_text(segments: list[dict[str, Any]], include_timestamps: bool = True) -> str:
    lines: list[str] = []
    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        if include_timestamps:
            lines.append(f"[{seg.get('start_time', '00:00:00')}] {text}")
        else:
            lines.append(text)
    return "\n".join(lines) + ("\n" if lines else "")


def render_summary_markdown(summary: dict[str, Any], meta: dict[str, Any] | None = None) -> str:
    meta = meta or {}
    title = meta.get("subj_name") or f"课程 {meta.get('lesson_id', '')}".strip()
    lines: list[str] = [f"# {title} — AI 课程概要", ""]

    info_items: list[str] = []
    if meta.get("lesson_id"):
        info_items.append(f"- 课次 ID: `{meta['lesson_id']}`")
    if meta.get("begin_time"):
        info_items.append(f"- 上课时间: {meta['begin_time']}")
    if meta.get("teachers"):
        teachers = meta["teachers"]
        if isinstance(teachers, list):
            teachers = "、".join(str(t) for t in teachers if t)
        if teachers:
            info_items.append(f"- 教师: {teachers}")
    if meta.get("classroom"):
        info_items.append(f"- 教室: {meta['classroom']}")
    if info_items:
        lines.extend(info_items)
        lines.append("")

    if summary.get("full_overview"):
        lines.extend(["## 总览", "", str(summary["full_overview"]).strip(), ""])

    key_points = summary.get("key_points") or []
    if key_points:
        lines.extend(["## 核心要点", ""])
        for pt in key_points:
            lines.append(f"- {pt}")
        lines.append("")

    sections = summary.get("sections") or []
    if sections:
        lines.extend(["## 分段摘要", ""])
        for idx, sec in enumerate(sections, start=1):
            heading = sec.get("overview") or f"段落 {idx}"
            time_label = _format_time_ranges(sec.get("time_ranges"))
            if time_label:
                lines.append(f"### {idx}. {heading} ({time_label})")
            else:
                lines.append(f"### {idx}. {heading}")
            lines.append("")
            if sec.get("content"):
                lines.append(str(sec["content"]).strip())
                lines.append("")

    mindmap = summary.get("mindmap")
    nodes = mindmap.get("nodes") if isinstance(mindmap, dict) else None
    if isinstance(nodes, list) and nodes:
        lines.extend(["## 思维导图", ""])
        _render_mindmap_nodes(nodes, lines, depth=0)
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _format_time_ranges(raw: Any) -> str:
    if not raw:
        return ""
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                bg = item.get("bg")
                ed = item.get("ed")
                start = item.get("start") if item.get("start") is not None else item.get("startTime")
                end = item.get("end") if item.get("end") is not None else item.get("endTime")
                if bg is not None or ed is not None:
                    s_val = float(bg) / 1000.0 if bg is not None else None
                    e_val = float(ed) / 1000.0 if ed is not None else None
                else:
                    s_val = float(start) if start is not None else None
                    e_val = float(end) if end is not None else None
                if s_val is not None and e_val is not None:
                    parts.append(f"{format_hms(s_val)}–{format_hms(e_val)}")
                elif s_val is not None:
                    parts.append(format_hms(s_val))
            elif isinstance(item, str):
                parts.append(item)
        return ", ".join(parts)
    return str(raw)


def _render_mindmap_nodes(nodes: list[Any], lines: list[str], depth: int) -> None:
    indent = "  " * depth
    for node in nodes:
        if not isinstance(node, dict):
            continue
        label = str(node.get("label") or "").strip()
        time_label = _format_time_ranges(node.get("timeRanges") or node.get("time_ranges"))
        if label:
            suffix = f" ({time_label})" if time_label else ""
            lines.append(f"{indent}- {label}{suffix}")
        children = node.get("children")
        if isinstance(children, list) and children:
            _render_mindmap_nodes(children, lines, depth + 1)


def _is_auth_expired_json(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    status = payload.get("status")
    msg = str(payload.get("message") or "")
    if status == 401:
        return True
    if "用户未登录" in msg or "登录已过期" in msg:
        return True
    return False


class FtnuaaClient:
    """Strictly read-only async API client for NUAA Feitian Cloud Classroom."""

    def __init__(
        self,
        settings: Settings,
        token_manager: TokenManager | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.token_manager = token_manager or TokenManager(settings)
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._last_req_ts: float = 0.0
        self._pace_lock: asyncio.Lock | None = None
        self._terms_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._courses_cache: dict[int | None, tuple[float, list[dict[str, Any]]]] = {}

    def clear_cache(self) -> None:
        """Clear in-memory TTL caches for terms and courses."""
        self._terms_cache = None
        self._courses_cache.clear()

    def get_http(self) -> httpx.AsyncClient:
        """Lazily create and return the underlying AsyncClient (follow_redirects=False)."""
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                headers={"User-Agent": self.settings.user_agent},
                timeout=self.settings.api_timeout,
                follow_redirects=False,
                transport=self._transport,
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
        self._http = None

    async def __aenter__(self) -> FtnuaaClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _assert_readonly_request(self, method: str, path: str) -> None:
        m = method.upper()
        if m == "GET":
            return
        if m == "POST" and path in _READONLY_POST_PATHS:
            return
        raise FtnuaaError(
            f"拒绝执行非白名单请求: {m} {path}",
            code=UNSAFE_OPERATION,
            hint="ftnuaa_mcp 严格只读，仅允许 GET 与白名单只读 POST 接口。",
        )

    async def _pace_request(self) -> None:
        delay_s = self.settings.request_delay_ms / 1000.0
        if delay_s <= 0:
            return
        try:
            if self._pace_lock is None:
                self._pace_lock = asyncio.Lock()
            async with self._pace_lock:
                elapsed = time.monotonic() - self._last_req_ts
                if self._last_req_ts > 0 and elapsed < delay_s:
                    await asyncio.sleep(delay_s - elapsed)
                self._last_req_ts = time.monotonic()
        except RuntimeError as exc:
            if "different loop" not in str(exc):
                raise
            self._pace_lock = asyncio.Lock()
            self._last_req_ts = time.monotonic()

    async def _raw_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        req_timeout: float | None = None,
    ) -> httpx.Response:
        self._assert_readonly_request(method, path)
        url = validate_url(f"{self.settings.base_url}{path}", self.settings, allow_http_media=False)
        http = self.get_http()

        auth_attempt = 0
        transient_attempt = 0
        while True:
            token = await self.token_manager.get_token(http)
            await self._pace_request()
            headers = {
                "User-Agent": self.settings.user_agent,
                "jwt-token": token,
            }
            try:
                resp = await http.request(
                    method.upper(),
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=req_timeout or self.settings.api_timeout,
                    follow_redirects=False,
                )
            except httpx.RequestError as exc:
                if transient_attempt < _MAX_TRANSIENT_RETRIES:
                    transient_attempt += 1
                    await asyncio.sleep(0.5 * transient_attempt)
                    continue
                raise FtnuaaError(
                    f"网络请求失败或超时 ({path}): {type(exc).__name__}",
                    code=NETWORK_ERROR,
                    retryable=True,
                ) from exc

            if resp.status_code == 412:
                raise FtnuaaAntiBotError(f"请求 {path} 触发 HTTP 412 反机器人校验。")

            if 300 <= resp.status_code < 400:
                raise FtnuaaAuthError(
                    f"{path} 返回重定向 HTTP {resp.status_code}（已拦截以防止 jwt-token 泄露），会话可能已失效。",
                    code=AUTH_EXPIRED,
                )

            if resp.status_code in _RETRYABLE_STATUS_CODES and transient_attempt < _MAX_TRANSIENT_RETRIES:
                transient_attempt += 1
                await asyncio.sleep(0.5 * transient_attempt)
                continue

            if resp.status_code == 401:
                if auth_attempt == 0:
                    self.token_manager.invalidate()
                    self.clear_cache()
                    auth_attempt += 1
                    continue
                raise FtnuaaAuthError(
                    f"鉴权失败：重试刷新令牌后 {path} 仍返回 HTTP 401。",
                    code=AUTH_EXPIRED,
                )

            if resp.status_code == 200:
                ctype = (resp.headers.get("content-type") or "").lower()
                if "application/json" in ctype:
                    try:
                        maybe_json = resp.json()
                    except Exception:
                        maybe_json = None
                    if _is_auth_expired_json(maybe_json):
                        if auth_attempt == 0:
                            self.token_manager.invalidate()
                            self.clear_cache()
                            auth_attempt += 1
                            continue
                        msg = str(maybe_json.get("message") or "401")
                        raise FtnuaaAuthError(
                            f"会话已过期（{path}: {msg}）。",
                            code=AUTH_EXPIRED,
                        )
            return resp

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        resp = await self._raw_request(method, path, params=params, json_body=json_body)
        if resp.status_code != 200:
            raise FtnuaaAPIError(
                f"{method} {path} returned HTTP {resp.status_code}: {resp.text[:200]}",
                code=HTTP_ERROR,
                retryable=resp.status_code in _RETRYABLE_STATUS_CODES,
                details={"status_code": resp.status_code},
            )
        try:
            payload = resp.json()
        except Exception as exc:
            raise FtnuaaAPIError(
                f"{method} {path} returned non-JSON response.",
                code=PARSE_FAILED,
            ) from exc
        if _is_auth_expired_json(payload):
            raise FtnuaaAuthError(
                f"会话已过期（{path}: {payload.get('message') or '401'}）。",
                code=AUTH_EXPIRED,
            )
        if isinstance(payload, dict) and payload.get("status") not in (None, 200):
            raise FtnuaaAPIError(
                f"{method} {path} error status={payload.get('status')}: {payload.get('message') or ''}",
                code=HTTP_ERROR,
                details={"api_status": payload.get("status")},
            )
        return payload

    async def get_current_user(self) -> dict[str, Any]:
        payload = await self._request_json("GET", "/v1/currentuser")
        data = payload.get("data") if isinstance(payload, dict) else {}
        if not isinstance(data, dict):
            data = {}
        return {
            "id": data.get("id"),
            "user_code": data.get("userCode"),
            "user_name": data.get("userName"),
            "org_name": data.get("orgaName"),
            "roles": data.get("userRoleCode") or [],
        }

    async def list_terms(self) -> list[dict[str, Any]]:
        ttl = self.settings.cache_ttl_seconds
        now = time.monotonic()
        if ttl > 0 and self._terms_cache is not None and now < self._terms_cache[0]:
            return copy.deepcopy(self._terms_cache[1])
        payload = await self._request_json("GET", "/v1/list/termYear", params={"page": 1, "size": 50})
        raw_items = payload if isinstance(payload, list) else (payload.get("data") if isinstance(payload, dict) else [])
        terms: list[dict[str, Any]] = []
        for item in raw_items or []:
            if not isinstance(item, dict):
                continue
            terms.append(
                {
                    "term_id": item.get("id"),
                    "academic_year": item.get("acyeCode"),
                    "term_num": item.get("acteTerm"),
                    "is_current": bool(item.get("currentTerm")),
                    "begin_date": format_ms_timestamp(item.get("acteBeginDate")),
                    "end_date": format_ms_timestamp(item.get("acteEndDate")),
                }
            )
        if ttl > 0:
            self._terms_cache = (time.monotonic() + ttl, copy.deepcopy(terms))
        return terms

    async def _fetch_courses_page_set(self, term_id: int | None) -> list[dict[str, Any]]:
        ttl = self.settings.cache_ttl_seconds
        now = time.monotonic()
        cached = self._courses_cache.get(term_id)
        if ttl > 0 and cached is not None and now < cached[0]:
            return copy.deepcopy(cached[1])
        records: list[dict[str, Any]] = []
        page_index = 1
        while True:
            params: dict[str, Any] = {"page.pageIndex": page_index, "page.pageSize": 50}
            if term_id is not None:
                params["acteId"] = term_id
            payload = await self._request_json("GET", "/v1/group_subject_vod_list/t-1", params=params)
            data = payload.get("data") if isinstance(payload, dict) else {}
            if not isinstance(data, dict):
                break
            batch = data.get("records") or []
            records.extend(r for r in batch if isinstance(r, dict))
            page_count = int(data.get("pageCount") or 1)
            if page_index >= page_count or not batch:
                break
            page_index += 1
        if ttl > 0:
            self._courses_cache[term_id] = (time.monotonic() + ttl, copy.deepcopy(records))
        return records

    async def list_courses(
        self,
        term_id: int | None = None,
        keyword: str = "",
        include_all_terms: bool = False,
        progress_cb: ProgressCallback | None = None,
    ) -> list[dict[str, Any]]:
        raw_records: list[dict[str, Any]] = []
        if include_all_terms and term_id is None:
            terms = await self.list_terms()
            seen_tecl: set[Any] = set()
            total_terms = max(1, len(terms))
            for idx, term in enumerate(terms, start=1):
                if progress_cb is not None:
                    label = f"{term.get('academic_year') or ''}-{term.get('term_num') or ''}"
                    await progress_cb(idx, total_terms, f"正在拉取学期课程 {idx}/{total_terms}: {label}")
                tid = term.get("term_id")
                for rec in await self._fetch_courses_page_set(int(tid) if tid is not None else None):
                    key = rec.get("teclId")
                    if key in seen_tecl:
                        continue
                    seen_tecl.add(key)
                    raw_records.append(rec)
        else:
            raw_records = await self._fetch_courses_page_set(term_id)

        kw = keyword.strip().lower()
        courses: list[dict[str, Any]] = []
        for rec in raw_records:
            teachers = [str(t) for t in (rec.get("teacNames") or []) if t]
            term_label = ""
            if rec.get("acyeBeginYear") and rec.get("acyeEndYear"):
                term_label = f"{rec['acyeBeginYear']}-{rec['acyeEndYear']}-{rec.get('acteName') or ''}"
            item = {
                "tecl_id": rec.get("teclId"),
                "subj_id": rec.get("subjId"),
                "subj_code": rec.get("subjCode"),
                "subj_name": rec.get("subjName"),
                "tecl_code": rec.get("teclCode"),
                "tecl_name": rec.get("teclName"),
                "teachers": teachers,
                "term_id": rec.get("acteId"),
                "term_label": term_label,
                "classroom": rec.get("clroName"),
                "lesson_count": rec.get("courTimes"),
                "ppt_slice_count": rec.get("coursePptSliceCount") or 0,
                "latest_lesson_id": rec.get("id"),
            }
            if kw:
                haystack = " ".join(
                    [
                        str(item["subj_name"] or ""),
                        " ".join(teachers),
                        str(item["tecl_code"] or ""),
                        str(item["tecl_name"] or ""),
                    ]
                ).lower()
                if kw not in haystack:
                    continue
            courses.append(item)
        return courses

    async def list_course_lessons(
        self,
        tecl_id: int,
        asc: bool = True,
        week: int | None = None,
        only_with_vod: bool = False,
    ) -> list[dict[str, Any]]:
        lessons: list[dict[str, Any]] = []
        page_index = 1
        asc_str = "true" if asc else "false"
        while True:
            params = {
                "page.pageIndex": page_index,
                "page.pageSize": 200,
                "teclIds": tecl_id,
                "page.orders[0].asc": asc_str,
                "page.orders[0].field": "courBeginTime",
            }
            payload = await self._request_json("GET", "/v1/subject_vod_list_new", params=params)
            data = payload.get("data") if isinstance(payload, dict) else {}
            if not isinstance(data, dict):
                break
            batch = data.get("records") or []
            if not batch:
                break
            for rec in batch:
                if not isinstance(rec, dict):
                    continue
                rec_week_raw = rec.get("weekNumber") if rec.get("weekNumber") is not None else rec.get("week")
                rec_week: int | str | None = rec_week_raw
                if isinstance(rec_week_raw, str) and rec_week_raw.strip().isdigit():
                    rec_week = int(rec_week_raw.strip())
                has_vod = (rec.get("vodStatus") == 5) or (rec.get("vodEnable") == 1)
                if week is not None:
                    try:
                        if rec_week is None or int(rec_week) != int(week):
                            continue
                    except (TypeError, ValueError):
                        continue
                if only_with_vod and not has_vod:
                    continue
                lessons.append(
                    {
                        "lesson_id": rec.get("id"),
                        "tecl_id": rec.get("teclId") or tecl_id,
                        "subj_name": rec.get("subjName"),
                        "teachers": [str(t) for t in (rec.get("teacNames") or []) if t],
                        "classroom": rec.get("clroName"),
                        "begin_time": rec.get("courBeginTime"),
                        "end_time": rec.get("courEndTime"),
                        "week": rec_week,
                        "section": rec.get("letiNumber"),
                        "has_vod": bool(has_vod),
                        "vod_status": rec.get("vodStatus"),
                        "has_subtitles": bool(rec.get("courTransferFlag")),
                        "has_ai_ppt": rec.get("coursePptSliceStatus") == 5,
                        "has_resources": bool(rec.get("resourceFlag")),
                    }
                )
            row_count = int(data.get("rowCount") or 0)
            page_count = int(data.get("pageCount") or 0)
            if (page_count and page_index >= page_count) or (row_count and page_index * 200 >= row_count):
                break
            if len(batch) < 200:
                break
            page_index += 1
        return lessons

    async def get_lesson_detail(self, lesson_id: int, include_urls: bool = False) -> dict[str, Any]:
        # Note: course_vod_urls_new uses `courseId`; getVodCourseVideo uses `courId`.
        vod_payload = await self._request_json("GET", "/v1/course_vod_urls_new", params={"courseId": lesson_id})
        data = vod_payload.get("data") if isinstance(vod_payload, dict) else {}
        if not isinstance(data, dict):
            data = {}

        size_by_view: dict[int, dict[str, Any]] = {}
        try:
            vid_payload = await self._request_json("GET", "/v1/getVodCourseVideo", params={"courId": lesson_id})
            for item in (vid_payload.get("data") if isinstance(vid_payload, dict) else []) or []:
                if isinstance(item, dict) and item.get("avcvViewNum") is not None:
                    size_by_view[int(item["avcvViewNum"])] = item
        except FtnuaaAPIError:
            pass

        ai_features: dict[str, Any] = {}
        try:
            ai_payload = await self._request_json(
                "POST",
                "/v1/course/ai/getAiFunctionShow",
                json_body={"courseId": lesson_id},
            )
            ai_data = ai_payload.get("data") if isinstance(ai_payload, dict) else {}
            if isinstance(ai_data, dict) and ai_data:
                ai_features = {
                    "summary": bool(ai_data.get("courseSummaryShow")),
                    "ppt": bool(ai_data.get("pptShow")),
                    "subtitles": bool(ai_data.get("transferShow")),
                    "translate": bool(ai_data.get("translateShow")),
                }
        except FtnuaaAPIError:
            pass

        views: list[dict[str, Any]] = []
        for raw_view in data.get("courseVodViewList") or []:
            if not isinstance(raw_view, dict):
                continue
            vnum = raw_view.get("viewNum")
            vnum_int = int(vnum) if vnum is not None else 0
            meta_vid = size_by_view.get(vnum_int, {})
            size_bytes = meta_vid.get("voreSize")
            size_mb = round(float(size_bytes) / (1024 * 1024), 2) if isinstance(size_bytes, (int, float)) else None
            entry: dict[str, Any] = {
                "view_num": vnum_int,
                "view_name": VIEW_NUM_NAMES.get(vnum_int, f"视角{vnum_int}"),
                "vod_id": raw_view.get("vodId") or meta_vid.get("vodId"),
                "duration_seconds": raw_view.get("vodTime"),
                "size_bytes": size_bytes,
                "size_mb": size_mb,
                "filename": meta_vid.get("voreName"),
            }
            if include_urls:
                entry["url"] = raw_view.get("url")
            views.append(entry)

        teachers: list[str] = []
        if isinstance(data.get("tecList"), list):
            teachers = [
                str(t.get("userName") or t.get("teacherName"))
                for t in data["tecList"]
                if isinstance(t, dict) and (t.get("userName") or t.get("teacherName"))
            ]
        elif data.get("tecName"):
            teachers = [str(data["tecName"])]

        return {
            "lesson_id": data.get("id") or lesson_id,
            "tecl_id": data.get("teclId"),
            "subj_name": data.get("subjName") or data.get("courName"),
            "teachers": teachers,
            "classroom": data.get("classRoomName") or data.get("clroCode"),
            "begin_time": format_ms_timestamp(data.get("courBeginTime")),
            "end_time": format_ms_timestamp(data.get("courEndTime")),
            "section": data.get("letiNumber"),
            "section_label": data.get("letiName"),
            "vod_status": data.get("lvcrVodStatus"),
            "ai_features": ai_features,
            "views": views,
        }

    async def get_lesson_subtitles(
        self,
        lesson_id: int,
        keyword: str = "",
        max_segments: int = 0,
        *,
        start_seconds: float | None = None,
        end_seconds: float | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        if start_seconds is not None and end_seconds is not None and end_seconds < start_seconds:
            raise FtnuaaError(
                f"时间窗无效：end_seconds ({end_seconds}) 小于 start_seconds ({start_seconds})。",
                code=INVALID_INPUT,
            )
        payload = await self._request_json(
            "GET",
            "/v1/course_vod_subtitle_with_keyword",
            params={"courseId": lesson_id},
        )
        data = payload.get("data") if isinstance(payload, dict) else {}
        raw_list = (data.get("courseTransferEsDtoList") if isinstance(data, dict) else []) or []

        kw = keyword.strip().lower()
        segments: list[dict[str, Any]] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            text = str(item.get("res") or "").strip()
            if kw and kw not in text.lower():
                continue
            start_ms = int(item.get("bg") or 0)
            end_ms = int(item.get("ed") or start_ms)
            if start_seconds is not None and (end_ms / 1000.0) < start_seconds:
                continue
            if end_seconds is not None and (start_ms / 1000.0) > end_seconds:
                continue
            segments.append(
                {
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "start_time": format_hms(start_ms / 1000.0),
                    "end_time": format_hms(end_ms / 1000.0),
                    "text": text,
                }
            )
        total_matched = len(segments)
        safe_offset = max(0, int(offset))
        sliced = segments[safe_offset:]
        if max_segments and max_segments > 0:
            sliced = sliced[:max_segments]
        returned = len(sliced)
        has_more = (safe_offset + returned) < total_matched
        return {
            "lesson_id": lesson_id,
            "total_segments": total_matched,
            "returned_segments": returned,
            "offset": safe_offset,
            "has_more": has_more,
            "truncated": has_more,
            "segments": sliced,
        }

    async def get_lesson_ai_summary(self, lesson_id: int) -> dict[str, Any]:
        payload = await self._request_json("GET", f"/v1/course/ai/textSummary/{lesson_id}")
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return {
                "lesson_id": lesson_id,
                "available": False,
                "full_overview": "",
                "key_points": [],
                "sections": [],
                "mindmap": None,
            }
        summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
        sections: list[dict[str, Any]] = []
        for skim in summary.get("documentSkims") or []:
            if not isinstance(skim, dict):
                continue
            sections.append(
                {
                    "overview": skim.get("overview"),
                    "content": skim.get("content"),
                    "time_ranges": skim.get("timeRanges"),
                }
            )
        return {
            "lesson_id": lesson_id,
            "available": True,
            "full_overview": summary.get("fullOverview") or "",
            "key_points": summary.get("keyPoints") or [],
            "sections": sections,
            "mindmap": data.get("mindmap"),
        }

    async def get_lesson_ai_ppt(
        self,
        lesson_id: int,
        include_ocr: bool = True,
        *,
        keyword: str = "",
        page_start: int | None = None,
        page_end: int | None = None,
        max_slides: int = 0,
    ) -> dict[str, Any]:
        if page_start is not None and page_end is not None and page_end < page_start:
            raise FtnuaaError(
                f"页码范围无效：page_end ({page_end}) 小于 page_start ({page_start})。",
                code=INVALID_INPUT,
            )
        payload = await self._request_json("GET", "/v1/course/ai/ppt", params={"courseId": lesson_id})
        data = payload.get("data") if isinstance(payload, dict) else None
        doc_list = (data.get("docList") if isinstance(data, dict) else None) or []
        if not doc_list:
            return {
                "lesson_id": lesson_id,
                "available": False,
                "slide_count": 0,
                "total_slides": 0,
                "matched_slides": 0,
                "truncated": False,
                "slides": [],
            }

        kw = keyword.strip().lower()
        total_slides = 0
        matched: list[dict[str, Any]] = []
        for idx, doc in enumerate(doc_list, start=1):
            if not isinstance(doc, dict):
                continue
            total_slides += 1
            if page_start is not None and idx < page_start:
                continue
            if page_end is not None and idx > page_end:
                continue
            keywords = doc.get("textKeywordList") or []
            ocr_text = str(doc.get("ocrText") or "")
            if kw:
                haystack = (ocr_text + " " + " ".join(str(k) for k in keywords)).lower()
                if kw not in haystack:
                    continue
            seek = float(doc.get("imageSeekTime") or 0)
            entry: dict[str, Any] = {
                "index": idx,
                "image_id": doc.get("imageId"),
                "seek_seconds": seek,
                "timestamp": format_hms(seek),
                "image_url": doc.get("imageUrl"),
                "keywords": keywords,
            }
            if include_ocr:
                entry["ocr_text"] = ocr_text
            matched.append(entry)

        matched_slides = len(matched)
        truncated = False
        if max_slides and max_slides > 0 and matched_slides > max_slides:
            matched = matched[:max_slides]
            truncated = True
        return {
            "lesson_id": lesson_id,
            "available": True,
            "slide_count": len(matched),
            "total_slides": total_slides,
            "matched_slides": matched_slides,
            "truncated": truncated,
            "slides": matched,
        }

    def _normalize_resource_url(self, raw_url: Any) -> str:
        text = str(raw_url or "").strip()
        if not text:
            return ""
        parsed = urlparse(text)
        if parsed.scheme:
            return text
        base_parsed = urlparse(self.settings.base_url)
        if text.startswith("/"):
            origin = f"{base_parsed.scheme}://{base_parsed.netloc}/"
            return urljoin(origin, text)
        return urljoin(f"{self.settings.base_url}/", text)

    async def list_course_resources(
        self,
        tecl_id: int,
        lesson_id: int | None = None,
        *,
        include_urls: bool = False,
    ) -> dict[str, Any]:
        raw_items: list[dict[str, Any]] = []
        reported_total: int | None = None
        page_size = 100
        for page_index in range(1, 51):
            body: dict[str, Any] = {
                "teclId": tecl_id,
                "page": {"pageIndex": page_index, "pageSize": page_size},
            }
            if lesson_id is not None:
                body["courId"] = lesson_id
            payload = await self._request_json("POST", "/v1/resource/upload/list", json_body=body)
            data = payload.get("data") if isinstance(payload, dict) else {}
            if not isinstance(data, dict):
                break
            batch = data.get("list") if isinstance(data.get("list"), list) else (data.get("records") or [])
            if not isinstance(batch, list) or not batch:
                break
            raw_items.extend(r for r in batch if isinstance(r, dict))
            if data.get("totalCount") is not None:
                try:
                    reported_total = int(data["totalCount"])
                except (TypeError, ValueError):
                    pass
            elif data.get("rowCount") is not None:
                try:
                    reported_total = int(data["rowCount"])
                except (TypeError, ValueError):
                    pass
            if len(batch) < page_size:
                break
            if reported_total is not None and len(raw_items) >= reported_total:
                break

        normalized: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_items, start=1):
            rid_raw = item.get("id")
            if rid_raw is None:
                rid_raw = item.get("resourceId")
            if rid_raw is None:
                rid_raw = item.get("fileId")
            resource_id = str(rid_raw) if rid_raw is not None else f"res_{idx}"

            raw_url = (
                item.get("downloadUrl")
                or item.get("fileUrl")
                or item.get("resourceUrl")
                or item.get("url")
                or item.get("path")
                or ""
            )
            full_url = self._normalize_resource_url(raw_url)
            url_name = Path(urlparse(full_url).path).name if full_url else ""
            name = str(
                item.get("fileName")
                or item.get("resourceName")
                or item.get("name")
                or item.get("title")
                or url_name
                or resource_id
            ).strip()
            ext = Path(name).suffix.lower() or (Path(url_name).suffix.lower() if url_name else "")

            size_raw = item.get("fileSize")
            if size_raw is None:
                size_raw = item.get("resourceSize")
            if size_raw is None:
                size_raw = item.get("size")
            size_bytes: int | None = None
            size_mb: float | None = None
            if size_raw is not None:
                try:
                    size_bytes = int(float(size_raw))
                    size_mb = round(size_bytes / (1024 * 1024), 2)
                except (TypeError, ValueError):
                    size_bytes = None

            item_lesson_id = item.get("courId")
            if item_lesson_id is None:
                item_lesson_id = item.get("lessonId")
            if item_lesson_id is None:
                item_lesson_id = item.get("courseId")

            upload_raw = item.get("uploadTime") or item.get("createTime") or item.get("gmtCreate")
            if isinstance(upload_raw, (int, float)):
                upload_time = format_ms_timestamp(upload_raw)
            else:
                upload_time = str(upload_raw) if upload_raw else None

            entry: dict[str, Any] = {
                "resource_id": resource_id,
                "name": name,
                "ext": ext,
                "size_bytes": size_bytes,
                "size_mb": size_mb,
                "lesson_id": item_lesson_id,
                "upload_time": upload_time,
                "downloadable": bool(full_url),
            }
            if include_urls:
                entry["url"] = full_url or None
            normalized.append(entry)

        return {
            "tecl_id": tecl_id,
            "lesson_id": lesson_id,
            "total": reported_total if reported_total is not None else len(normalized),
            "resources": normalized,
        }

    async def fetch_subtitle_export(self, lesson_id: int, fmt: str) -> tuple[bytes, dict[str, str]]:
        resp = await self._raw_request(
            "POST",
            "/v1/course/ai/course/subtitle/export",
            params={"courseId": lesson_id, "format": fmt},
            req_timeout=self.settings.download_timeout,
        )
        if resp.status_code != 200:
            raise FtnuaaAPIError(
                f"Subtitle export returned HTTP {resp.status_code}",
                code=HTTP_ERROR,
                retryable=resp.status_code in _RETRYABLE_STATUS_CODES,
            )
        return resp.content, {k.lower(): v for k, v in resp.headers.items()}

    async def fetch_summary_docx(self, lesson_id: int) -> tuple[bytes, dict[str, str]]:
        resp = await self._raw_request(
            "GET",
            f"/v1/course/ai/summary/export/{lesson_id}",
            req_timeout=self.settings.download_timeout,
        )
        if resp.status_code != 200:
            raise FtnuaaAPIError(
                f"Summary export returned HTTP {resp.status_code}",
                code=HTTP_ERROR,
                retryable=resp.status_code in _RETRYABLE_STATUS_CODES,
            )
        if not resp.content.startswith(_ZIP_MAGIC):
            ctype = (resp.headers.get("content-type") or "").lower()
            if "json" in ctype or resp.content.lstrip().startswith(b"{"):
                raise FtnuaaAPIError(f"Summary export returned error payload: {resp.text[:200]}")
            raise FtnuaaAPIError("Summary export did not return a valid DOCX/ZIP file.", code=PARSE_FAILED)
        return resp.content, {k.lower(): v for k, v in resp.headers.items()}
