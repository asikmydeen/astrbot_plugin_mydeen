"""Role-based tool filtering.

Mirrors the allowlists at `telegram-bot/main.py:118-126`, but applied as a
deny-filter against the live MCP tool set (172 tools at current count). We
match by tool name prefix and explicit name sets.

Owners see everything. Parents get calendar/health/expense/memory/mood/meal/
chore/list/context/digest tools. Children get a minimal read-mostly set.
"""

from __future__ import annotations

from typing import Any

# Prefixes that are always off-limits for non-owners.
_OWNER_ONLY_PREFIXES = (
    "ship_",          # all infra ops
    "crew_",          # agent crews
    "agent_",         # agent_run / agent_status / agent_list / agent_cancel
    "dash_",          # infra dashboards
    "qdrant_",        # vector db admin
    "vault_",         # password vault
    "home_",          # home assistant control
    "webhook_",       # webhook management
    "auto_",          # autopilot / auto-automation
)

# Individual owner-only tools (not matching a prefix).
_OWNER_ONLY_NAMES = {
    "research",
    "predict",
    "decide",
    "plan",
    "tutor_solve",
    "tutor_quiz",
    "career_eval",
    "career_scan",
}

# Parent allowlist — name prefixes are allowed.
_PARENT_ALLOWED_PREFIXES = (
    "memory_",
    "cal_",
    "expense_",
    "health_",
    "mood_",
    "meal_",
    "chore_",
    "food_",
    "list_",
    "link_",
    "journal_",
    "notify_",
    "person_",
    "countdown_",
    "snippet_",
    "reward_",
    "context_",
    "digest_",
    "family_",
    "shortcut_",
    "voice_",
    "trilium_",  # if we later register trilium_search as llm_tool
)

# Child allowlist — read-oriented only.
_CHILD_ALLOWED_NAMES = {
    "cal_today",
    "cal_upcoming",
    "cal_family",
    "memory_search",
    "health_today",
    "family_my_chores",
    "family_my_points",
    "family_scoreboard",
    "family_whats_for_dinner",
    "countdown_list",
    "trilium_search",
}


def _allowed_for_role(tool_name: str, role: str) -> bool:
    if role == "owner":
        return True

    if role == "child":
        return tool_name in _CHILD_ALLOWED_NAMES

    # parent
    if tool_name in _OWNER_ONLY_NAMES:
        return False
    for p in _OWNER_ONLY_PREFIXES:
        if tool_name.startswith(p):
            return False
    for p in _PARENT_ALLOWED_PREFIXES:
        if tool_name.startswith(p):
            return True
    # default-deny for parents on tools we haven't explicitly allowed
    return False


def filter_tools_for_role(tool_set: Any, role: str) -> list[str]:
    """Return the list of tool names that should be DROPPED for this role.

    `tool_set` is AstrBot's ToolSet (see astrbot.core.provider) — it exposes
    iteration yielding objects with a `.name` attribute. We just return the
    names; the caller is responsible for actually removing them.
    """
    dropped: list[str] = []
    try:
        for tool in tool_set:
            name = getattr(tool, "name", None)
            if not name:
                continue
            if not _allowed_for_role(name, role):
                dropped.append(name)
    except TypeError:
        # Fall back to .tools attribute if the ToolSet isn't iterable directly
        tools = getattr(tool_set, "tools", None) or []
        for tool in tools:
            name = getattr(tool, "name", None)
            if not name:
                continue
            if not _allowed_for_role(name, role):
                dropped.append(name)
    return dropped


def inject_member_param(tool_name: str, args: dict, member_name: str) -> dict:
    """Auto-fill `member` when a tool expects it but the LLM omitted it.

    Mirrors `_inject_member()` at `telegram-bot/main.py:138-146`. Most of the
    memory-mcp family tools accept `member` — if the caller leaves it blank, we
    fill it with the speaker's name so logs/health/chores attribute correctly.
    """
    if not isinstance(args, dict):
        return args
    tools_that_want_member = {
        "cal_add",
        "chore_add",
        "chore_complete",
        "mood_checkin",
        "meal_plan",
        "food_log",
        "family_done",
        "health_log",
    }
    if tool_name in tools_that_want_member and not args.get("member"):
        args["member"] = member_name
    return args
