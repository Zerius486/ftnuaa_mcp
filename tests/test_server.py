"""Unit tests for FastMCP tool registration and offline health_check."""

from __future__ import annotations

import asyncio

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
    "download_lesson_video",
    "download_lesson_materials",
    "download_course_replays",
}


def test_all_12_tools_registered() -> None:
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert len(names) == 12
    assert names == EXPECTED_TOOLS


def test_offline_health_check_never_leaks_secrets() -> None:
    res = health_check(check_online=False)
    assert res["ok"] is True
    assert "local" in res
    assert "online" not in res
    assert "value" not in str(res["local"]).lower()
