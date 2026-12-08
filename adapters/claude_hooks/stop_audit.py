#!/usr/bin/env python3
"""Claude Code Stop hook for SIM: non-blocking audit notice for pending proposals."""

from __future__ import annotations

import json
import os
import sys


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
        if (ws_store_dir / "proposals.json").is_file():
            store = SIMStore(ws_store_dir, public_safe=True, lock_timeout=2.0)
            audit = store.audit()
            pending = audit.get("pending_proposals") or []
            if pending:
                sys.stderr.write(
                    f"[SIM] {len(pending)} pending pre-committed proposal(s) awaiting objective eval ingestion: "
                    f"{', '.join(pending[:5])}\n"
                )
    except Exception:
        pass
    sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
