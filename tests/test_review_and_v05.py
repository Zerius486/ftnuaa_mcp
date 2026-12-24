"""Offline tests for v0.5.0 AI review engine, caching, slicing, resources, and CLI."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import httpx
import pytest

from ftnuaa_mcp import server as mcp_server
from ftnuaa_mcp.cli import _run_async_command, build_parser
from ftnuaa_mcp.client import FtnuaaClient, render_summary_markdown
from ftnuaa_mcp.config import Settings
from ftnuaa_mcp.downloader import (
    download_course_replays,
    download_course_resource,
    download_lesson_materials,
)
from ftnuaa_mcp.errors import INVALID_INPUT, FtnuaaAntiBotError, FtnuaaError
from ftnuaa_mcp.review import (
    export_course_outline,
    parse_slides_ocr_markdown,
    parse_srt_segments,
    parse_summary_markdown,
    parse_txt_segments,
    render_lecture_notes_markdown,
    search_course_content,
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
        cache_ttl_seconds=300.0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_terms_and_courses_ttl_cache(tmp_path: Path) -> None:
    async def run() -> None:
        calls = {"terms": 0, "courses": 0}

        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/v1/list/termYear"):
                calls["terms"] += 1
                return httpx.Response(200, json=[{"id": 1, "acyeCode": "2026-2027", "acteTerm": 1, "currentTerm": True}])
            if req.url.path.endswith("/v1/group_subject_vod_list/t-1"):
                calls["courses"] += 1
                return httpx.Response(
                    200,
                    json={"status": 200, "data": {"pageCount": 1, "records": [{"teclId": 100, "subjName": "数电"}]}},
                )
            return httpx.Response(404)

        async with FtnuaaClient(_make_settings(tmp_path, cache_ttl_seconds=60.0), transport=httpx.MockTransport(handler)) as client:
            t1 = await client.list_terms()
            t1[0]["academic_year"] = "MUTATED"
            t2 = await client.list_terms()
            assert t2[0]["academic_year"] == "2026-2027"
            assert calls["terms"] == 1

            c1 = await client.list_courses()
            c2 = await client.list_courses()
            assert len(c1) == len(c2) == 1
            assert calls["courses"] == 1

            client.clear_cache()
            await client.list_terms()
            await client.list_courses()
            assert calls["terms"] == 2
            assert calls["courses"] == 2

        # cache_ttl_seconds=0 disables cache
        async with FtnuaaClient(_make_settings(tmp_path, cache_ttl_seconds=0.0), transport=httpx.MockTransport(handler)) as client:
            await client.list_terms()
            await client.list_terms()
            assert calls["terms"] == 4

    asyncio.run(run())


def test_subtitles_window_paging_and_file_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        raw_segs = [
            {"bg": 10_000, "ed": 15_000, "res": "开场白"},
            {"bg": 60_000, "ed": 70_000, "res": "卡诺图化简方法"},
            {"bg": 75_000, "ed": 85_000, "res": "卡诺图无关项"},
            {"bg": 120_000, "ed": 130_000, "res": "触发器基础"},
        ]

        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/v1/course_vod_subtitle_with_keyword"):
                return httpx.Response(200, json={"status": 200, "data": {"courseTransferEsDtoList": raw_segs}})
            return httpx.Response(404)

        settings = _make_settings(tmp_path)
        async with FtnuaaClient(settings, transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(FtnuaaError) as exc:
                await client.get_lesson_subtitles(1, start_seconds=100, end_seconds=50)
            assert exc.value.code == INVALID_INPUT

            sliced = await client.get_lesson_subtitles(1, start_seconds=55, end_seconds=125, offset=1, max_segments=1)
            assert sliced["total_segments"] == 3
            assert sliced["returned_segments"] == 1
            assert sliced["offset"] == 1
            assert sliced["has_more"] is True
            assert sliced["truncated"] is True
            assert sliced["segments"][0]["text"] == "卡诺图无关项"

            monkeypatch.setattr(mcp_server, "_CLIENT", client)
            exported = await mcp_server.get_lesson_subtitles(
                lesson_id=1,
                format="srt",
                start_seconds=60,
                end_seconds=90,
                export_format="file",
                subdir="exports",
            )
            bad = await mcp_server.get_lesson_subtitles(lesson_id=1, export_format="file", subdir="../escape")
            return exported, bad

    exported, bad = asyncio.run(run())
    assert exported["ok"] is True
    out_path = Path(exported["path"])
    assert out_path.is_file()
    assert "卡诺图化简方法" in out_path.read_text(encoding="utf-8")
    assert bad["ok"] is False and bad["error_code"] == INVALID_INPUT


def test_ppt_filter_and_page_validation(tmp_path: Path) -> None:
    async def run() -> None:
        docs = [
            {"imageId": 1, "imageSeekTime": 10, "imageUrl": "https://vodserver.nuaa.edu.cn/1.jpg", "ocrText": "目录", "textKeywordList": ["简介"]},
            {"imageId": 2, "imageSeekTime": 60, "imageUrl": "https://vodserver.nuaa.edu.cn/2.jpg", "ocrText": "拉普拉斯变换", "textKeywordList": ["变换"]},
            {"imageId": 3, "imageSeekTime": 120, "imageUrl": "https://vodserver.nuaa.edu.cn/3.jpg", "ocrText": "逆拉普拉斯", "textKeywordList": ["反演"]},
            {"imageId": 4, "imageSeekTime": 180, "imageUrl": "https://vodserver.nuaa.edu.cn/4.jpg", "ocrText": "总结", "textKeywordList": ["习题"]},
        ]

        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"status": 200, "data": {"docList": docs}})

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(FtnuaaError) as exc:
                await client.get_lesson_ai_ppt(5, page_start=4, page_end=2)
            assert exc.value.code == INVALID_INPUT

            filtered = await client.get_lesson_ai_ppt(5, keyword="拉普拉斯", page_start=2, page_end=4, max_slides=1)
            assert filtered["total_slides"] == 4
            assert filtered["matched_slides"] == 2
            assert filtered["slide_count"] == 1
            assert filtered["truncated"] is True
            assert filtered["slides"][0]["index"] == 2

    asyncio.run(run())


def test_resources_pagination_download_and_redirect_header_strip(tmp_path: Path) -> None:
    async def run() -> None:
        seen_redirect_headers: dict[str, str] = {}
        page1_items = [
            {"id": i, "fileName": f"file_{i}.pdf", "fileSize": 1024, "courId": 10, "downloadUrl": f"/jy-application-resourcemanage/dl/{i}.pdf"}
            for i in range(1, 101)
        ]
        page2_items = [
            {"id": 101, "fileName": "课件../恶意?.pdf", "fileSize": 2048, "downloadUrl": "http://ft.nuaa.edu.cn/jy-application-resourcemanage/dl/101.pdf"}
        ]

        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/v1/resource/upload/list"):
                body = json.loads(req.content.decode())
                pidx = body["page"]["pageIndex"]
                if pidx == 1:
                    return httpx.Response(200, json={"status": 200, "data": {"totalCount": 101, "list": page1_items}})
                return httpx.Response(200, json={"status": 200, "data": {"totalCount": 101, "list": page2_items}})
            if req.url.path.endswith("/dl/101.pdf"):
                assert req.headers.get("jwt-token")
                return httpx.Response(302, headers={"Location": "https://vodserver.nuaa.edu.cn/files/101.pdf"})
            if str(req.url) == "https://vodserver.nuaa.edu.cn/files/101.pdf":
                seen_redirect_headers.update({k.lower(): v for k, v in req.headers.items()})
                return httpx.Response(200, content=b"%PDF-1.4 OK", headers={"content-length": "11"})
            if req.url.path.endswith("/v1/subject_vod_list_new"):
                return httpx.Response(200, json={"status": 200, "data": {"rowCount": 0, "pageCount": 1, "records": []}})
            return httpx.Response(404)

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
            listing = await client.list_course_resources(88, include_urls=False)
            assert listing["total"] == 101
            assert len(listing["resources"]) == 101
            assert "url" not in listing["resources"][0]
            assert listing["resources"][-1]["ext"] == ".pdf"

            with pytest.raises(FtnuaaError) as exc:
                await download_course_resource(client, 88, "999999")
            assert exc.value.code == INVALID_INPUT

            dl = await download_course_resource(client, 88, "101", subdir="res")
            assert dl["status"] == "downloaded"
            assert "jwt-token" not in seen_redirect_headers
            assert "authorization" not in seen_redirect_headers
            assert "cookie" not in seen_redirect_headers

            # Also verify download_course_replays(..., include_resources=True)
            def batch_handler(req: httpx.Request) -> httpx.Response:
                if req.url.path.endswith("/v1/resource/upload/list"):
                    return httpx.Response(200, json={"status": 200, "data": {"totalCount": 1, "list": page2_items}})
                return handler(req)

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(batch_handler)) as client:
            batch = await download_course_replays(client, 88, include_video=False, include_resources=True)
            assert batch["resources"]["downloaded"] == 1
        return dl

    dl = asyncio.run(run())
    assert Path(dl["path"]).read_bytes() == b"%PDF-1.4 OK"


def test_ppt_bounded_concurrency_and_412_abort(tmp_path: Path) -> None:
    async def run() -> None:
        in_flight = 0
        max_in_flight = 0

        docs = [
            {"imageId": i, "imageSeekTime": i * 30, "imageUrl": f"https://vodserver.nuaa.edu.cn/slide_{i}.jpg", "ocrText": f"页{i}", "textKeywordList": [f"k{i}"]}
            for i in range(1, 7)
        ]

        async def handler(req: httpx.Request) -> httpx.Response:
            nonlocal in_flight, max_in_flight
            p = req.url.path
            if p.endswith("/v1/course/ai/ppt"):
                return httpx.Response(200, json={"status": 200, "data": {"docList": docs}})
            if p.startswith("/slide_"):
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                await asyncio.sleep(0.03)
                in_flight -= 1
                return httpx.Response(200, content=b"\xff\xd8\xff\xe0JPG", headers={"content-length": "7"})
            return httpx.Response(200, json={"status": 200, "data": {}})

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
            res = await download_lesson_materials(
                client,
                77,
                include_subtitles=False,
                include_summary=False,
                include_ppt=True,
                include_lecture_notes=True,
                subdir="conc",
                detail={"lesson_id": 77, "subj_name": "并发课", "ai_features": {}},
            )
        assert res["ppt"]["downloaded"] == 6
        assert 2 <= max_in_flight <= 4
        assert res["lecture_notes"]["status"] == "downloaded"

        async def handler_412(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/v1/course/ai/ppt"):
                return httpx.Response(200, json={"status": 200, "data": {"docList": docs[:3]}})
            if req.url.path.startswith("/slide_"):
                return httpx.Response(412, text="challenge")
            return httpx.Response(200, json={"status": 200, "data": {}})

        async with FtnuaaClient(_make_settings(tmp_path), transport=httpx.MockTransport(handler_412)) as client:
            with pytest.raises(FtnuaaAntiBotError):
                await download_lesson_materials(
                    client,
                    78,
                    include_subtitles=False,
                    include_summary=False,
                    include_ppt=True,
                    include_lecture_notes=False,
                    subdir="conc412",
                    detail={"lesson_id": 78, "ai_features": {}},
                )
        return res

    res = asyncio.run(run())
    ocr_text = Path(res["ppt"]["index_file"]).read_text(encoding="utf-8")
    positions = [ocr_text.index(f"## 第 {i} 页") for i in range(1, 7)]
    assert positions == sorted(positions)


def test_lecture_notes_three_modes_and_empty_guard() -> None:
    meta = {"lesson_id": 500, "tecl_id": 10, "subj_name": "数字电路", "begin_time": "2026-11-01 08:00:00", "week": 9, "section": 1, "teachers": ["张老师"]}
    slides = [
        {"index": 1, "seek_seconds": 30.0, "timestamp": "00:00:30", "filename": "001_00m30s.jpg", "keywords": ["门电路"], "ocr_text": "与门"},
        {"index": 2, "seek_seconds": 400.0, "timestamp": "00:06:40", "filename": "002_06m40s.jpg", "keywords": ["溢出"], "ocr_text": "未归入章节"},
    ]
    segs = [
        {"start_ms": 25_000, "end_ms": 30_000, "start_time": "00:00:25", "end_time": "00:00:30", "text": "逻辑代数开篇"},
        {"start_ms": 650_000, "end_ms": 660_000, "start_time": "00:10:50", "end_time": "00:11:00", "text": "十分钟后内容"},
    ]
    summary = {
        "available": True,
        "full_overview": "全课概览",
        "key_points": ["要点A"],
        "sections": [{"overview": "第一章", "content": "讲解与门", "time_ranges": [{"bg": 0, "ed": 120_000}]}],
        "mindmap": {"nodes": [{"label": "根"}]},
    }

    # Mode 1: summary.sections skeleton + overflow + mindmap
    md1 = render_lecture_notes_markdown(meta, summary=summary, slides=slides, segments=segs)
    assert md1.startswith("---\n")
    assert "![第 1 页 (00:00:30)](ppt_slides/001_00m30s.jpg)" in md1
    assert "<details><summary>课堂逐字稿" in md1
    assert "## 其他补充片段" in md1
    assert "002_06m40s.jpg" in md1
    assert "十分钟后内容" in md1
    assert "## 思维导图" in md1

    # Mode 2: fallback to PPT intervals
    md2 = render_lecture_notes_markdown(meta, slides=slides, segments=segs)
    assert "## 按 PPT 时间轴" in md2
    assert "### 第 1 页 (00:00:30–00:06:40)" in md2

    # Mode 3: fallback to 10-minute transcript buckets
    md3 = render_lecture_notes_markdown(meta, segments=segs)
    assert "## 按时间分段逐字稿" in md3
    assert "### 00:00:00–00:10:00" in md3
    assert "### 00:10:00–00:20:00" in md3

    # Empty guard
    assert render_lecture_notes_markdown(meta) == ""


def test_parsers_roundtrip() -> None:
    meta = {"lesson_id": 12, "subj_name": "测试", "teachers": ["李老师"]}
    raw_summary = {
        "full_overview": "总览内容",
        "key_points": ["关键1", "关键2"],
        "sections": [{"overview": "开篇", "content": "正文内容", "time_ranges": [{"bg": 60_000, "ed": 180_000}]}],
        "mindmap": {"nodes": [{"label": "根节点", "children": [{"label": "子节点"}]}]},
    }
    parsed_s = parse_summary_markdown(render_summary_markdown(raw_summary, meta))
    assert parsed_s["available"] is True
    assert parsed_s["full_overview"] == "总览内容"
    assert parsed_s["key_points"] == ["关键1", "关键2"]
    assert parsed_s["sections"][0]["time_ranges"] == [{"bg": 60_000, "ed": 180_000}]
    assert parsed_s["mindmap"]["nodes"][0]["children"][0]["label"] == "子节点"

    srt = "1\n00:00:01,000 --> 00:00:03,000\n第一句\n\n2\n00:01:02,500 --> 00:01:05,000\n第二句\n"
    assert len(parse_srt_segments(srt)) == 2
    assert parse_txt_segments("[00:00:10] 你好\n[00:00:20] 世界\n")[0]["end_ms"] == 20_000

    ocr_md = "## 第 1 页 (00:01:05) — `001_01m05s.jpg`\n\n关键词: 卡诺图, 化简\n\n最小项合并\n"
    parsed_p = parse_slides_ocr_markdown(ocr_md)
    assert parsed_p[0]["filename"] == "001_01m05s.jpg"
    assert parsed_p[0]["keywords"] == ["卡诺图", "化简"]
    assert parsed_p[0]["ocr_text"] == "最小项合并"


def test_local_first_search_and_outline_export(tmp_path: Path) -> None:
    async def run() -> None:
        dl = tmp_path / "downloads"
        lesson_dir = dl / "数字电路_100" / "2026-10-15_第7周_第1节_1001"
        ppt_dir = lesson_dir / "ppt_slides"
        ppt_dir.mkdir(parents=True)
        (lesson_dir / "subtitles.srt").write_text(
            "1\n00:00:01,000 --> 00:00:04,000\n今天讲解卡诺图\n\n"
            "2\n00:00:05,000 --> 00:00:09,000\n利用卡诺图进行逻辑化简\n\n"
            "3\n00:00:10,000 --> 00:00:12,000\n接下来看例题\n",
            encoding="utf-8",
        )
        (lesson_dir / "summary.md").write_text(
            render_summary_markdown(
                {
                    "full_overview": "掌握卡诺图化简技巧",
                    "key_points": ["相邻最小项合并"],
                    "sections": [{"overview": "化简规则", "content": "卡诺图圈选原则", "time_ranges": [{"bg": 5000, "ed": 30000}]}],
                },
                {"lesson_id": 1001, "subj_name": "数字电路"},
            ),
            encoding="utf-8",
        )
        (ppt_dir / "slides_ocr.md").write_text(
            "## 第 2 页 (00:00:20) — `002_00m20s.jpg`\n\n关键词: 卡诺图\n\n化简示例\n",
            encoding="utf-8",
        )

        # Corrupt 7-byte stub in another local lesson must be ignored
        stub_dir = dl / "数字电路_100" / "2026-10-22_第8周_第1节_1002"
        stub_dir.mkdir(parents=True)
        (stub_dir / "subtitles.txt").write_text("字幕\n", encoding="utf-8")

        # local_only search works with NO credentials and NO network
        no_auth_settings = _make_settings(tmp_path, jwt_token_env="", download_dir=dl)
        async with FtnuaaClient(no_auth_settings, transport=httpx.MockTransport(lambda req: httpx.Response(500))) as client:
            res = await search_course_content(client, 100, "卡诺图 化简", local_only=True)
            assert res["online_lessons_fetched"] == 0
            assert res["local_hits"] == 4
            assert {h["source"] for h in res["hits"]} == {"subtitles", "summary", "ppt"}
            sub_hit = next(h for h in res["hits"] if h["source"] == "subtitles")
            assert sub_hit["timestamp"] == "00:00:05"
            assert "今天讲解卡诺图" in sub_hit["context"]

            outline_local = await export_course_outline(client, 100, local_only=True)
            assert outline_local["with_summary"] == 1
            assert outline_local["missing_summary"] == 1

        # Hybrid online fill + max_online_lessons + 412 abort
        def hybrid_handler(req: httpx.Request) -> httpx.Response:
            p = req.url.path
            if p.endswith("/v1/subject_vod_list_new"):
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "data": {
                            "rowCount": 3,
                            "pageCount": 1,
                            "records": [
                                {"id": 1001, "teclId": 100, "subjName": "数字电路", "courBeginTime": "2026-10-15 08:00:00", "weekNumber": 7, "letiNumber": 1, "courTransferFlag": 1, "coursePptSliceStatus": 5},
                                {"id": 1002, "teclId": 100, "subjName": "数字电路", "courBeginTime": "2026-10-22 08:00:00", "weekNumber": 8, "letiNumber": 1, "courTransferFlag": 1, "coursePptSliceStatus": 0},
                                {"id": 1003, "teclId": 100, "subjName": "数字电路", "courBeginTime": "2026-10-29 08:00:00", "weekNumber": 9, "letiNumber": 1, "courTransferFlag": 1, "coursePptSliceStatus": 0},
                            ],
                        },
                    },
                )
            if p.endswith("/v1/course_vod_subtitle_with_keyword"):
                return httpx.Response(200, json={"status": 200, "data": {"courseTransferEsDtoList": [{"bg": 3000, "ed": 6000, "res": "在线卡诺图化简"}]}})
            if p.endswith("/v1/course/ai/textSummary/1002"):
                return httpx.Response(200, json={"status": 200, "data": {"summary": {"fullOverview": "第八周总结", "keyPoints": [], "documentSkims": []}}})
            return httpx.Response(200, json={"status": 200, "data": None})

        async with FtnuaaClient(_make_settings(tmp_path, download_dir=dl), transport=httpx.MockTransport(hybrid_handler)) as client:
            res_hyb = await search_course_content(client, 100, "卡诺图 化简", local_only=False, max_online_lessons=1)
            assert res_hyb["online_lessons_fetched"] == 1
            assert res_hyb["online_lessons_skipped_by_limit"] == 1
            assert res_hyb["online_hits"] >= 1

            outline_hyb = await export_course_outline(client, 100, week_from=7, week_to=9, local_only=False)
            assert outline_hyb["local_summaries"] == 1
            assert outline_hyb["online_summaries"] == 1
            assert outline_hyb["missing_summary"] == 1

            with pytest.raises(FtnuaaError) as exc:
                await export_course_outline(client, 100, week_from=10, week_to=5, local_only=True)
            assert exc.value.code == INVALID_INPUT

        def handler_412(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/v1/subject_vod_list_new"):
                return httpx.Response(
                    200,
                    json={"status": 200, "data": {"rowCount": 1, "pageCount": 1, "records": [{"id": 2001, "teclId": 100, "weekNumber": 1, "courTransferFlag": 1}]}},
                )
            return httpx.Response(412, text="challenge")

        async with FtnuaaClient(_make_settings(tmp_path, download_dir=dl), transport=httpx.MockTransport(handler_412)) as client:
            with pytest.raises(FtnuaaAntiBotError):
                await search_course_content(client, 100, "卡诺图", local_only=False)
        return outline_local

    outline_local = asyncio.run(run())
    outline_text = Path(outline_local["path"]).read_text(encoding="utf-8")
    assert "## 第 7 周" in outline_text
    assert "_暂无 AI 概要_" in outline_text


def test_cli_v05_subcommands_parse_and_run(tmp_path: Path) -> None:
    parser = build_parser()
    assert parser.parse_args(["subtitles", "10", "--start-seconds", "60", "--end-seconds", "120", "--export-file"]).export_file is True
    assert parser.parse_args(["summary", "10", "--format", "md"]).format == "md"
    assert parser.parse_args(["ppt", "10", "--keyword", "k", "--page-start", "1", "--page-end", "3"]).page_end == 3
    assert parser.parse_args(["resources", "20", "--include-urls"]).include_urls is True
    assert parser.parse_args(["download-resource", "20", "res_1"]).resource_id == "res_1"
    assert parser.parse_args(["search", "20", "关键词", "--local-only"]).local_only is True
    assert parser.parse_args(["export-outline", "20", "--week-from", "1", "--week-to", "8", "--local-only"]).week_to == 8
    assert parser.parse_args(["download-materials", "10", "--no-lecture-notes"]).no_lecture_notes is True
    assert parser.parse_args(["download-course", "20", "--no-lecture-notes", "--include-resources"]).include_resources is True

    settings = _make_settings(tmp_path, jwt_token_env="")
    dl = settings.download_dir / "课程_20" / "2026-10-01_第1周_第1节_99"
    dl.mkdir(parents=True)
    (dl / "summary.md").write_text(render_summary_markdown({"full_overview": "测试概览"}, {"lesson_id": 99}), encoding="utf-8")

    code_s, out_s = asyncio.run(_run_async_command(parser.parse_args(["search", "20", "测试", "--local-only"]), settings))
    assert code_s == 0 and out_s["local_hits"] == 1

    code_o, out_o = asyncio.run(_run_async_command(parser.parse_args(["export-outline", "20", "--local-only"]), settings))
    assert code_o == 0 and Path(out_o["path"]).is_file()
