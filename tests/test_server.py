"""Unit tests for FastMCP tool registration, prompts, and offline health_check."""

from __future__ import annotations

import asyncio

from ftnuaa_mcp import __version__
from ftnuaa_mcp.server import health_check, mcp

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

EXPECTED_PROMPTS = {
    "review_lesson",
    "exam_cram_outline",
    "sync_course_replays",
    "find_topic_in_course",
}


def test_all_15_tools_and_4_prompts_registered() -> None:
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert len(names) == 15
    assert names == EXPECTED_TOOLS
    # Ensure arbitrary output_dir is NOT exposed on any MCP write/export tool
    for tool in tools:
        assert "output_dir" not in tool.inputSchema.get("properties", {})

    prompts = asyncio.run(mcp.list_prompts())
    assert {p.name for p in prompts} == EXPECTED_PROMPTS


def test_offline_health_check_never_leaks_secrets() -> None:
    res = asyncio.run(health_check(check_online=False))
    assert res["ok"] is True
    assert res["service"] == "ftnuaa_mcp"
    assert res["version"] == __version__
    assert "local" in res
    assert "online" not in res
    assert "credentials_status" in res["local"]
    assert "value" not in str(res["local"]).lower()
