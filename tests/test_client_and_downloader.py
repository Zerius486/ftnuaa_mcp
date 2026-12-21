"""Offline unit tests for FtnuaaClient and downloader helpers."""

from __future__ import annotations

import base64
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from ftnuaa_mcp.client import FtnuaaClient, render_summary_markdown
from ftnuaa_mcp.config import DEFAULT_USER_AGENT, Settings, resolve_target_dir
from ftnuaa_mcp.downloader import (
    download_lesson_materials,
    select_views,
    stream_download_file,
)


def _fresh_jwt() -> str:
    h = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode()
    p = base64.urlsafe_b64encode(b'{"exp":4102444800}').rstrip(b"=").decode()
    return f"{h}.{p}.sig"


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        base_url="http://ft.nuaa.edu.cn/jy-application-resourcemanage",
        project_root=tmp_path,
        cookie_file=None,
        auth_file=None,
        jwt_token_env=_fresh_jwt(),
        cookie_env="",
        download_dir=tmp_path / "downloads",
    )


def _make_zip(filename: str, content: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, content.encode("utf-8"))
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
    # Without PPT, auto falls back to 教师2
    assert [v["view_num"] for v in select_views(views[:2], "auto")] == [2]


def test_resolve_target_dir_blocks_traversal(tmp_path: Path) -> None:
    base = tmp_path / "downloads"
    assert resolve_target_dir(base, "数字电路/第13周") == (base / "数字电路" / "第13周").resolve()
    with pytest.raises(ValueError):
        resolve_target_dir(base, "../escape")
    with pytest.raises(ValueError):
        resolve_target_dir(base, "/etc/passwd")


def test_user_agent_header_and_lesson_detail_param_names(tmp_path: Path) -> None:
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
                        "courseVodViewList": [{"viewNum": 5, "vodId": 100, "vodTime": 3300, "url": "https://vod/ppt.mp4"}],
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

    with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
        detail = client.get_lesson_detail(10001, include_urls=False)
    assert all(ua == DEFAULT_USER_AGENT for ua in seen_ua)
    assert seen_queries["/jy-application-resourcemanage/v1/course_vod_urls_new"]["courseId"] == "10001"
    assert seen_queries["/jy-application-resourcemanage/v1/getVodCourseVideo"]["courId"] == "10001"
    assert detail["views"][0]["view_name"] == "PPT"
    assert detail["views"][0]["size_mb"] == 1.0
    assert "url" not in detail["views"][0]


def test_download_lesson_materials_extracts_zip_and_fallback(tmp_path: Path) -> None:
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
                            "documentSkims": [{"overview": "开篇", "content": "内容A", "timeRanges": [{"start": 0, "end": 60}]}],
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

    with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
        res = download_lesson_materials(
            client,
            42,
            subtitle_formats="srt,txt,md",
            output_dir=str(tmp_path / "out"),
        )

    out_dir = tmp_path / "out"
    assert "你好世界" in (out_dir / "subtitles.srt").read_text(encoding="utf-8")
    assert "回退字幕文本" in (out_dir / "subtitles.txt").read_text(encoding="utf-8")
    assert "回退字幕文本" in (out_dir / "subtitles.md").read_text(encoding="utf-8")
    assert (out_dir / "summary.md").is_file()
    assert "课程总览" in (out_dir / "summary.md").read_text(encoding="utf-8")
    assert (out_dir / "summary.docx").read_bytes() == docx_bytes
    assert res["ppt"]["downloaded"] == 1
    assert (out_dir / "ppt_slides" / "001_01m05s.jpg").read_bytes().startswith(b"\xff\xd8\xff")
    assert "第一页OCR" in (out_dir / "ppt_slides" / "slides_ocr.md").read_text(encoding="utf-8")


def test_resumable_download_and_conflict_modes(tmp_path: Path) -> None:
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
                headers={"content-range": f"bytes 6-{len(payload)-1}/{len(payload)}"},
                content=payload[6:],
            )
        return httpx.Response(200, headers={"content-length": str(len(payload))}, content=payload)

    with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
        r1 = stream_download_file(client, "https://vodserver.nuaa.edu.cn/test.mp4", dest, on_conflict="skip")
        assert r1["status"] == "downloaded"
        assert r1["resumed"] is True
        assert seen_ranges[0] == "bytes=6-"
        assert dest.read_bytes() == payload
        assert not part.exists()

        # skip existing
        r2 = stream_download_file(client, "https://vodserver.nuaa.edu.cn/test.mp4", dest, on_conflict="skip")
        assert r2["status"] == "skipped"

        # rename existing
        r3 = stream_download_file(client, "https://vodserver.nuaa.edu.cn/test.mp4", dest, on_conflict="rename")
        assert r3["status"] == "downloaded"
        assert Path(r3["path"]).name == "video_1.mp4"

        # overwrite existing
        r4 = stream_download_file(client, "https://vodserver.nuaa.edu.cn/test.mp4", dest, on_conflict="overwrite")
        assert r4["status"] == "downloaded"
        assert Path(r4["path"]) == dest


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
