"""Opt-in Phase 2 companion for Wise Memory: coding-agent hooks, stdio MCP server, sync client and upgrade workbench.

This package sits cleanly outside ``sim_memory`` so core ``wisemem`` / ``sim-mem``
remains strictly bounded to ``--store`` with zero network or hook side effects.
"""

from .hooks import PRE_EDIT_SCHEMA, build_hook_config, pre_edit, write_hook_config
from .sync import SYNC_SCHEMA, sync_store
from .workbench import UPGRADE_PLAN_SCHEMA, build_upgrade_plan, format_upgrade_plan_markdown, format_upgrade_plan_text

__all__ = [
    "PRE_EDIT_SCHEMA",
    "SYNC_SCHEMA",
    "UPGRADE_PLAN_SCHEMA",
    "build_hook_config",
    "build_upgrade_plan",
    "format_upgrade_plan_markdown",
    "format_upgrade_plan_text",
    "pre_edit",
    "sync_store",
    "write_hook_config",
]
