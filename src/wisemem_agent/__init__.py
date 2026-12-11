"""Opt-in companion for Wise Memory: zero-noise hooks, automatic model-switch detection, stdio MCP, sync & upgrade workbench.

This package sits cleanly outside ``wisemem`` so core ``wisemem``
remains strictly bounded to ``--store`` with zero network or hook side effects.
"""

from .detect import DISCOVER_SCHEMA, RUNTIME_SCHEMA, detect_runtime, discover_agents, format_discover_text
from .hooks import (
    INIT_SCHEMA,
    PRE_EDIT_SCHEMA,
    SESSION_START_SCHEMA,
    build_agents_md_block,
    build_hook_config,
    build_skill_md,
    format_claude_hook_output,
    format_codex_hook_output,
    format_gemini_hook_output,
    format_init_text,
    init_agent_integrations,
    pre_edit,
    session_start,
    write_agents_md,
    write_hook_config,
    write_skill_file,
    write_skill_md,
)
from .record import record_measurement
from .sync import SYNC_SCHEMA, sync_store
from .workbench import UPGRADE_PLAN_SCHEMA, build_upgrade_plan, format_upgrade_plan_markdown, format_upgrade_plan_text

__all__ = [
    "DISCOVER_SCHEMA",
    "INIT_SCHEMA",
    "PRE_EDIT_SCHEMA",
    "RUNTIME_SCHEMA",
    "SESSION_START_SCHEMA",
    "SYNC_SCHEMA",
    "UPGRADE_PLAN_SCHEMA",
    "build_agents_md_block",
    "build_hook_config",
    "build_skill_md",
    "build_upgrade_plan",
    "detect_runtime",
    "discover_agents",
    "format_claude_hook_output",
    "format_codex_hook_output",
    "format_discover_text",
    "format_gemini_hook_output",
    "format_init_text",
    "format_upgrade_plan_markdown",
    "format_upgrade_plan_text",
    "init_agent_integrations",
    "pre_edit",
    "record_measurement",
    "session_start",
    "sync_store",
    "write_agents_md",
    "write_hook_config",
    "write_skill_file",
    "write_skill_md",
]
