"""End-to-end stdio MCP protocol tests for ftnuaa_mcp."""

from __future__ import annotations

import json
import os
import sys

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ftnuaa_mcp import __version__

EXPECTED_TOOLS = {
    "health_check",
    "list_terms",
    "list_courses",
    "list_course_lessons",
    "get_lesson_detail",
    "get_lesson_subtitles",
    "get_lesson_ai_summary",
    "get_lesson_ai_ppt",
    "list_course_resources",
    "download_course_resource",
    "search_course_content",
    "export_course_outline",
    "download_lesson_video",
    "download_lesson_materials",
    "download_course_replays",
}


def test_stdio_tools_annotations_prompts_and_sandbox() -> None:
    async def run() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "ftnuaa_mcp.server"],
            env=dict(os.environ),
        )
        with anyio.fail_after(30):
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.list_tools()
                    by_name = {t.name: t for t in result.tools}
                    assert set(by_name) == EXPECTED_TOOLS

                    # Verify ToolAnnotations & Pydantic schema metadata
                    assert by_name["health_check"].annotations.readOnlyHint is True
                    assert by_name["health_check"].annotations.openWorldHint is False
                    assert by_name["list_courses"].annotations.readOnlyHint is True
                    assert by_name["list_courses"].annotations.openWorldHint is True
                    assert by_name["download_lesson_video"].annotations.readOnlyHint is False
                    assert by_name["download_course_resource"].annotations.readOnlyHint is False
                    assert by_name["export_course_outline"].annotations.readOnlyHint is False
                    assert by_name["get_lesson_subtitles"].annotations.readOnlyHint is False
                    assert by_name["search_course_content"].annotations.readOnlyHint is True
                    assert by_name["download_lesson_video"].inputSchema["properties"]["lesson_id"]["minimum"] == 1
                    for tname in (
                        "download_lesson_video",
                        "download_lesson_materials",
                        "download_course_replays",
                        "download_course_resource",
                        "export_course_outline",
                        "get_lesson_subtitles",
                    ):
                        assert "output_dir" not in by_name[tname].inputSchema["properties"]

                    # Verify health_check tool output
                    health = await session.call_tool("health_check", {"check_online": False})
                    assert not health.isError
                    hc = json.loads(health.content[0].text)
                    assert hc["service"] == "ftnuaa_mcp"
                    assert hc["version"] == __version__
                    assert "allowed_domains" in hc
                    assert "credentials_status" in hc["local"]

                    # Verify structured error_code on traversal attempt
                    err_call = await session.call_tool(
                        "download_lesson_materials",
                        {"lesson_id": 123, "subdir": "../escape"},
                    )
                    err_json = json.loads(err_call.content[0].text)
                    assert err_json["ok"] is False
                    assert err_json["error_code"] == "INVALID_INPUT"

                    # Verify offline local-only search works without credentials or network
                    search_call = await session.call_tool(
                        "search_course_content",
                        {"tecl_id": 999999, "query": "test", "local_only": True},
                    )
                    search_json = json.loads(search_call.content[0].text)
                    assert search_json["ok"] is True
                    assert search_json["local_only"] is True
                    assert search_json["online_lessons_fetched"] == 0

                    # Verify built-in prompts
                    prompts = await session.list_prompts()
                    assert {p.name for p in prompts.prompts} == {
                        "review_lesson",
                        "exam_cram_outline",
                        "sync_course_replays",
                        "find_topic_in_course",
                    }
                    got = await session.get_prompt("find_topic_in_course", {"course_name": "电路", "topic": "拉普拉斯"})
                    assert "search_course_content" in got.messages[0].content.text

    anyio.run(run)
