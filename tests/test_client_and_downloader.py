"""Offline unit tests for async FtnuaaClient, security allowlists, and hardened downloader."""

from __future__ import annotations

import asyncio
import base64
import io
import zipfile
from pathlib import Path

import httpx
import pytest

from ftnuaa_mcp.client import (
    FtnuaaClient,
    render_subtitles_srt,
    render_summary_markdown,
)
from ftnuaa_mcp.config import (
    DEFAULT_USER_AGENT,
    Settings,
    resolve_target_dir,
    sanitize_name,
    validate_url,
)
from ftnuaa_mcp.downloader import (
    download_course_replays,
    download_lesson_materials,
    select_views,
    stream_download_file,
)
from ftnuaa_mcp.errors import (
    DOMAIN_NOT_ALLOWED,
    UNSAFE_OPERATION,
    FtnuaaAntiBotError,
    FtnuaaAPIError,
    FtnuaaAuthError,
    FtnuaaError,
)


def _fresh_jwt() -> str:
    h = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode()
    p = base64.urlsafe_b64encode(b'{"exp":4102444800}').rstrip(b"=").decode()
    return f"{h}.{p}.sig"


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    defaults = dict(
        base_url="http://ft.nuaa.edu.cn/jy-application-resourcemanage",
        project_root=tmp_path,
        cookie_file=None,
        auth_file=None,
        jwt_token_env=_fresh_jwt(),
        cookie_env="",
        download_dir=tmp_path / "downloads",
        request_delay_ms=0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _make_zip(filename: str, content: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, content.encode("utf-8"))
    return buf.getvalue()


def _make_empty_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w"):
        pass
    return buf.getvalue()


def test_select_views_modes() -> None:
    views = [
        {"view_num": 2, "view_name": "教师2", "url": "https://vod/2.mp4"},
        {"view_num": 3, "view_name": "学生1", "url": "https://vod/3.mp4"},
        {"view_num": 5, "view_name": "PPT", "url": "https://vod/5.mp4"},
    ]
    assert [v["view_num"] for v in select_views(views, "auto")] == [5]
    assert [v["view_num"] for v in select_views(views, "all")] == [2, 3, 5]
    assert [v["view_num"] for v in select_views(views, "2,5")] == [2, 5]
    assert [v["view_num"] for v in select_views(views, "ppt,教师2")] == [5, 2]
    assert [v["view_num"] for v in select_views(views, "teacher")] == [2]
    assert [v["view_num"] for v in select_views(views[:2], "auto")] == [2]


def test_resolve_target_dir_and_sanitize_windows_reserved(tmp_path: Path) -> None:
    base = tmp_path / "downloads"
    assert resolve_target_dir(base, "数字电路/第13周") == (base / "数字电路" / "第13周").resolve()
    with pytest.raises(FtnuaaError):
        resolve_target_dir(base, "../escape")
    with pytest.raises(FtnuaaError):
        resolve_target_dir(base, "/etc/passwd")
    with pytest.raises(FtnuaaError):
        resolve_target_dir(base, "", output_dir=str(tmp_path / "outside"), allow_external_output_dir=False)
    assert resolve_target_dir(base, "", output_dir=str(tmp_path / "outside"), allow_external_output_dir=True) == (tmp_path / "outside").resolve()

    assert sanitize_name("CON") == "_CON"
    assert sanitize_name("nul.txt") == "_nul.txt"
    assert "\x00" not in sanitize_name("abc\x00def\x1fghi")


def test_validate_url_and_readonly_post_allowlist(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    assert validate_url("http://ft.nuaa.edu.cn/jy-application-resourcemanage/v1/currentuser", settings, allow_http_media=False)
    assert validate_url("https://vodserver.nuaa.edu.cn/a/b.mp4", settings)
    with pytest.raises(FtnuaaError) as exc1:
        validate_url("https://evil.example.com/a.mp4", settings)
    assert exc1.value.code == DOMAIN_NOT_ALLOWED
    with pytest.raises(FtnuaaError) as exc2:
        validate_url("file:///etc/passwd", settings)
    assert exc2.value.code == DOMAIN_NOT_ALLOWED

    async def run() -> None:
        async with FtnuaaClient(settings, transport=httpx.MockTransport(lambda req: httpx.Response(200))) as client:
            with pytest.raises(FtnuaaError) as exc3:
                await client._raw_request("DELETE", "/v1/course/1")
            assert exc3.value.code == UNSAFE_OPERATION
            with pytest.raises(FtnuaaError) as exc4:
                await client._raw_request("POST", "/v1/vod/collection", json_body={})
            assert exc4.value.code == UNSAFE_OPERATION

    asyncio.run(run())


def test_api_redirect_blocked_no_token_leak(tmp_path: Path) -> None:
    async def run() -> None:
        seen_hosts: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen_hosts.append(req.url.host)
            return httpx.Response(302, headers={"Location": "https://other.example.com/steal"})

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(FtnuaaAuthError):
                await client.get_current_user()
        assert seen_hosts == ["ft.nuaa.edu.cn"]

    asyncio.run(run())


def test_user_agent_header_and_lesson_detail_param_names(tmp_path: Path) -> None:
    async def run() -> None:
        seen_ua: list[str] = []
        seen_queries: dict[str, dict[str, str]] = {}

        def handler(req: httpx.Request) -> httpx.Response:
            seen_ua.append(req.headers.get("user-agent", ""))
            seen_queries[req.url.path] = dict(req.url.params)
            if req.url.path.endswith("/v1/course_vod_urls_new"):
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "data": {
                            "id": 10001,
                            "subjName": "示例课程",
                            "courseVodViewList": [{"viewNum": 5, "vodId": 100, "vodTime": 3300, "url": "https://vodserver.nuaa.edu.cn/ppt.mp4"}],
                        },
                    },
                )
            if req.url.path.endswith("/v1/getVodCourseVideo"):
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "data": [{"avcvViewNum": 5, "vodId": 100, "voreName": "ppt.mp4", "voreSize": 1048576}],
                    },
                )
            if req.url.path.endswith("/v1/course/ai/getAiFunctionShow"):
                return httpx.Response(
                    200,
                    json={"status": 200, "data": {"courseSummaryShow": 1, "pptShow": 1, "transferShow": 1, "translateShow": 0}},
                )
            return httpx.Response(404)

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
            detail = await client.get_lesson_detail(10001, include_urls=False)
        assert all(ua == DEFAULT_USER_AGENT for ua in seen_ua)
        assert seen_queries["/jy-application-resourcemanage/v1/course_vod_urls_new"]["courseId"] == "10001"
        assert seen_queries["/jy-application-resourcemanage/v1/getVodCourseVideo"]["courId"] == "10001"
        assert detail["views"][0]["view_name"] == "PPT"
        assert detail["views"][0]["size_mb"] == 1.0
        assert "url" not in detail["views"][0]

    asyncio.run(run())


def test_download_lesson_materials_extracts_zip_and_rejects_empty_zip_and_stub(tmp_path: Path) -> None:
    async def run() -> None:
        srt_zip = _make_zip("字幕.srt", "1\n00:00:01,000 --> 00:00:03,000\n你好世界\n")
        docx_bytes = _make_zip("word/document.xml", "<doc/>")

        def handler(req: httpx.Request) -> httpx.Response:
            p = req.url.path
            if p.endswith("/v1/course_vod_urls_new"):
                return httpx.Response(200, json={"status": 200, "data": {"id": 42, "subjName": "测试课程", "courseVodViewList": []}})
            if p.endswith("/v1/getVodCourseVideo"):
                return httpx.Response(200, json={"status": 200, "data": []})
            if p.endswith("/v1/course/ai/getAiFunctionShow"):
                return httpx.Response(200, json={"status": 200, "data": {}})
            if p.endswith("/v1/course/ai/course/subtitle/export"):
                fmt = req.url.params.get("format")
                if fmt == "srt":
                    return httpx.Response(200, headers={"content-type": "application/zip"}, content=srt_zip)
                return httpx.Response(500, json={"code": "-1", "message": "txt unavailable"})
            if p.endswith("/v1/course_vod_subtitle_with_keyword"):
                return httpx.Response(
                    200,
                    json={"status": 200, "data": {"courseTransferEsDtoList": [{"bg": 1000, "ed": 4000, "res": "回退字幕文本"}]}},
                )
            if p.endswith("/v1/course/ai/textSummary/42"):
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "data": {
                            "summary": {
                                "fullOverview": "课程总览",
                                "keyPoints": ["要点1", "要点2"],
                                "documentSkims": [{"overview": "开篇", "content": "内容A", "timeRanges": [{"bg": 0, "ed": 60000}]}],
                            },
                            "mindmap": {"nodes": [{"label": "根节点", "children": [{"label": "子节点"}]}]},
                        },
                    },
                )
            if p.endswith("/v1/course/ai/summary/export/42"):
                return httpx.Response(
                    200,
                    headers={"content-type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
                    content=docx_bytes,
                )
            if p.endswith("/v1/course/ai/ppt"):
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "data": {
                            "docList": [
                                {
                                    "imageId": 1,
                                    "imageSeekTime": 65,
                                    "imageUrl": "https://vodserver.nuaa.edu.cn//assets/slide1.jpg",
                                    "ocrText": "第一页OCR",
                                    "textKeywordList": ["关键词"],
                                }
                            ]
                        },
                    },
                )
            if str(req.url) == "https://vodserver.nuaa.edu.cn//assets/slide1.jpg":
                return httpx.Response(200, content=b"\xff\xd8\xff\xe0FAKEJPG", headers={"content-length": "11"})
            return httpx.Response(404)

        out_dir = tmp_path / "downloads" / "out"
        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
            res = await download_lesson_materials(client, 42, subtitle_formats="srt,txt,md", subdir="out")

        assert "你好世界" in (out_dir / "subtitles.srt").read_text(encoding="utf-8")
        assert "回退字幕文本" in (out_dir / "subtitles.txt").read_text(encoding="utf-8")
        assert "回退字幕文本" in (out_dir / "subtitles.md").read_text(encoding="utf-8")
        assert (out_dir / "summary.md").is_file()
        assert (out_dir / "summary.docx").read_bytes() == docx_bytes
        assert res["ppt"]["downloaded"] == 1
        assert (out_dir / "ppt_slides" / "001_01m05s.jpg").read_bytes().startswith(b"\xff\xd8\xff")

        # Empty ZIP (PK\x05\x06) + 7-byte "字幕\n" stub must NOT be written, and existing corrupt files get ignored/marked unavailable
        empty_zip = _make_empty_zip()
        assert empty_zip.startswith(b"PK\x05\x06")
        stub_zip = _make_zip("字幕.txt", "字幕\n")

        def handler_empty(req: httpx.Request) -> httpx.Response:
            p = req.url.path
            if p.endswith("/v1/course/ai/course/subtitle/export"):
                return httpx.Response(200, content=empty_zip if req.url.params.get("format") == "srt" else stub_zip)
            if p.endswith("/v1/course_vod_subtitle_with_keyword"):
                return httpx.Response(200, json={"status": 200, "data": {"courseTransferEsDtoList": []}})
            return httpx.Response(200, json={"status": 200, "data": {}})

        empty_dir = tmp_path / "downloads" / "empty"
        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler_empty)) as client:
            res_empty = await download_lesson_materials(
                client,
                99,
                include_summary=False,
                include_ppt=False,
                subdir="empty",
                detail={"lesson_id": 99, "ai_features": {}},
            )
        assert all(item["status"] == "unavailable" for item in res_empty["subtitles"])
        assert not (empty_dir / "subtitles.srt").exists()
        assert not (empty_dir / "subtitles.txt").exists()

    asyncio.run(run())


def test_download_course_replays_aborts_on_412_and_skips_no_vod(tmp_path: Path) -> None:
    async def run() -> None:
        detail_calls = 0

        def handler_ok(req: httpx.Request) -> httpx.Response:
            nonlocal detail_calls
            p = req.url.path
            if p.endswith("/v1/subject_vod_list_new"):
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "data": {
                            "rowCount": 2,
                            "pageCount": 1,
                            "records": [
                                {"id": 1, "teclId": 10, "subjName": "课程", "courBeginTime": "2026-10-01 08:00:00", "weekNumber": 5, "letiNumber": 1, "vodStatus": 0, "vodEnable": 0},
                                {"id": 2, "teclId": 10, "subjName": "课程", "courBeginTime": None, "weekNumber": 5, "letiNumber": 2, "vodStatus": 0, "vodEnable": 0},
                            ],
                        },
                    },
                )
            if p.endswith("/v1/course_vod_urls_new"):
                detail_calls += 1
                return httpx.Response(200, json={"status": 200, "data": {"id": 1, "subjName": "课程", "courseVodViewList": []}})
            if p.endswith("/v1/getVodCourseVideo"):
                return httpx.Response(200, json={"status": 200, "data": []})
            if p.endswith("/v1/course/ai/getAiFunctionShow"):
                return httpx.Response(200, json={"status": 200, "data": {"courseSummaryShow": 0, "pptShow": 0, "transferShow": 0}})
            return httpx.Response(404)

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler_ok)) as client:
            res = await download_course_replays(client, 10, date_from="2026-10-01", include_video=True)
        # unknown_date lesson (id=2) must be excluded by date_from
        assert res["matched_lessons"] == 1
        assert detail_calls == 1
        assert res["with_errors"] == 0
        assert res["lessons"][0]["video"]["status"] == "unavailable"

        # HTTP 412 MUST propagate instead of being swallowed inside download_lesson_materials
        def handler_412(req: httpx.Request) -> httpx.Response:
            p = req.url.path
            if p.endswith("/v1/subject_vod_list_new"):
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "data": {"rowCount": 1, "pageCount": 1, "records": [{"id": 1, "teclId": 10, "subjName": "课程", "courBeginTime": "2026-10-01 08:00:00", "weekNumber": 5, "letiNumber": 1, "vodStatus": 5}]},
                    },
                )
            if p.endswith("/v1/course_vod_urls_new"):
                return httpx.Response(200, json={"status": 200, "data": {"id": 1, "subjName": "课程", "courseVodViewList": []}})
            if p.endswith("/v1/getVodCourseVideo"):
                return httpx.Response(200, json={"status": 200, "data": []})
            if p.endswith("/v1/course/ai/getAiFunctionShow"):
                return httpx.Response(200, json={"status": 200, "data": {}})
            return httpx.Response(412, text="challenge")

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler_412)) as client:
            with pytest.raises(FtnuaaAntiBotError):
                await download_course_replays(client, 10, include_video=False)

    asyncio.run(run())


def test_resumable_download_conflict_modes_and_fake_html(tmp_path: Path) -> None:
    async def run() -> None:
        payload = b"0123456789ABCDEF"
        dest = tmp_path / "dl" / "video.mp4"
        part = dest.with_name("video.mp4.part")
        dest.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(payload[:6])

        seen_ranges: list[str | None] = []

        def handler(req: httpx.Request) -> httpx.Response:
            r_hdr = req.headers.get("range")
            seen_ranges.append(r_hdr)
            if r_hdr == "bytes=6-":
                return httpx.Response(
                    206,
                    headers={"content-range": f"bytes 6-{len(payload)-1}/*", "content-length": str(len(payload) - 6)},
                    content=payload[6:],
                )
            return httpx.Response(200, headers={"content-length": str(len(payload))}, content=payload)

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
            r1 = await stream_download_file(client, "https://vodserver.nuaa.edu.cn/test.mp4", dest, on_conflict="skip")
            assert r1["status"] == "downloaded"
            assert r1["resumed"] is True
            assert seen_ranges[0] == "bytes=6-"
            assert dest.read_bytes() == payload
            assert not part.exists()

            r2 = await stream_download_file(client, "https://vodserver.nuaa.edu.cn/test.mp4", dest, on_conflict="skip")
            assert r2["status"] == "skipped"

            r3 = await stream_download_file(client, "https://vodserver.nuaa.edu.cn/test.mp4", dest, on_conflict="rename")
            assert r3["status"] == "downloaded"
            assert Path(r3["path"]).name == "video_1.mp4"

            r4 = await stream_download_file(client, "https://vodserver.nuaa.edu.cn/test.mp4", dest, on_conflict="overwrite")
            assert r4["status"] == "downloaded"
            assert Path(r4["path"]) == dest

        # Fake HTML 200 disguised as MP4 must be rejected
        def handler_html(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"<!DOCTYPE html><html><body>expired</body></html>")

        bad_dest = tmp_path / "dl" / "bad.mp4"
        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler_html)) as client:
            with pytest.raises(FtnuaaAPIError):
                await stream_download_file(client, "https://vodserver.nuaa.edu.cn/bad.mp4", bad_dest)
        assert not bad_dest.exists()

    asyncio.run(run())


def test_list_courses_lessons_and_srt_sequential_numbering(tmp_path: Path) -> None:
    srt = render_subtitles_srt(
        [
            {"start_ms": 0, "end_ms": 1000, "text": ""},
            {"start_ms": 1000, "end_ms": 2000, "text": "第一句"},
            {"start_ms": 2000, "end_ms": 3000, "text": "   "},
            {"start_ms": 3000, "end_ms": 4000, "text": "第二句"},
        ]
    )
    assert srt.startswith("1\n00:00:01,000 --> 00:00:02,000\n第一句\n\n2\n00:00:03,000 --> 00:00:04,000\n第二句\n")

    async def run() -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            p = req.url.path
            if p.endswith("/v1/list/termYear"):
                return httpx.Response(200, json=[{"id": 11, "acyeCode": "2026-2027", "acteTerm": 1, "currentTerm": True}])
            if p.endswith("/v1/group_subject_vod_list/t-1"):
                return httpx.Response(
                    200,
                    json={"status": 200, "data": {"pageCount": 1, "records": [{"teclId": 100, "subjName": "信号与系统", "teacNames": ["李老师"], "courTimes": 10}]}},
                )
            if p.endswith("/v1/subject_vod_list_new"):
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "data": {
                            "rowCount": 2,
                            "pageCount": 1,
                            "records": [
                                {"id": 1, "teclId": 100, "subjName": "信号与系统", "weekNumber": "3", "letiNumber": 1, "vodStatus": 5},
                                {"id": 2, "teclId": 100, "subjName": "信号与系统", "weekNumber": 4, "letiNumber": 1, "vodStatus": 5},
                            ],
                        },
                    },
                )
            return httpx.Response(404)

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
            courses = await client.list_courses(include_all_terms=True)
            assert len(courses) == 1 and courses[0]["tecl_id"] == 100
            lessons_w3 = await client.list_course_lessons(100, week=3)
            assert [item["lesson_id"] for item in lessons_w3] == [1]

    asyncio.run(run())


def test_render_summary_markdown() -> None:
    md = render_summary_markdown(
        {
            "full_overview": "概述内容",
            "key_points": ["点A"],
            "sections": [{"overview": "章节1", "content": "细节", "time_ranges": [{"bg": 1000, "ed": 5000}]}],
            "mindmap": {"nodes": [{"label": "主题"}]},
        },
        {"lesson_id": 123, "subj_name": "示例课程", "teachers": ["张老师"]},
    )
    assert "# 示例课程 — AI 课程概要" in md
    assert "张老师" in md
    assert "00:00:01–00:00:05" in md
    assert "- 主题" in md
