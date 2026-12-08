#!/usr/bin/env python3
"""Claude Code SessionStart hook for SIM.

Prints a frozen, bounded snapshot of active directives and verified SIM status
for the current canonical workspace. Strictly non-blocking and fail-open so it
never disrupts unrelated hooks (such as Orca) or breaks session startup.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    cwd = payload.get("cwd") or os.getcwd()
    try:
        from sim_memory.core import SIMStore, resolve_store_dir

        ws_store_dir = resolve_store_dir(workspace=cwd)
        blocks: list[str] = []

        if (ws_store_dir / "ledger.json").is_file():
            store = SIMStore(ws_store_dir, public_safe=True, lock_timeout=2.0)
            audit = store.audit()
            directives = store.list_directives(active_only=True)
            blocks.append(
                f"[SIM workspace={ws_store_dir}] verified_problems={audit['problems_count']} "
                f"accepted_attempts={audit['attempts_accepted']} pending_proposals={len(audit['pending_proposals'])} "
                f"active_directives={audit['active_directives']}"
            )
            if directives:
                blocks.append("Active workspace directives (SIM directives.json):")
                for d in directives[:20]:
                    blocks.append(f"- [{d['id']}/{d['category']}] {d['summary']}")
                if len(directives) > 20:
                    blocks.append(f"... ({len(directives) - 20} more via sim_directive_list)")
            if audit["problems_count"] > 0:
                blocks.append("Before editing prompts, harnesses, replay packs, skills, or hooks, call sim_read_context(mode='paper').")

        global_dir = resolve_store_dir(workspace=None)
        if global_dir != ws_store_dir and (global_dir / "directives.json").is_file():
            gstore = SIMStore(global_dir, public_safe=True, lock_timeout=2.0)
            gdirs = gstore.list_directives(active_only=True)
            if gdirs:
                blocks.append(f"[SIM global={global_dir}] active_directives={len(gdirs)}")
                for d in gdirs[:10]:
                    blocks.append(f"- [{d['id']}/{d['category']}] {d['summary']}")

        if blocks:
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": "\n".join(blocks)[:6000],
                }
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write("{}\n")
    except Exception:
        sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
