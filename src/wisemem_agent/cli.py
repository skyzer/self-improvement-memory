"""``wisemem-agent``: opt-in companion CLI for hooks, bidirectional sync and upgrade planning.

Explicit authority by subcommand:
- ``pre-edit``: read-only on ``--store`` (and stdin JSON).
- ``hook-config``: stdout-only by default; writes ONLY when ``--write <path>`` is passed.
- ``sync``: network client to ``--remote`` + transactional writes inside ``--store``.
- ``upgrade-plan``: read-only on ``--store``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from sim_memory import __version__
from sim_memory.core import SimError

from .hooks import build_hook_config, format_claude_hook_output, pre_edit, write_hook_config
from .sync import sync_store
from .workbench import build_upgrade_plan, format_upgrade_plan_markdown, format_upgrade_plan_text


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="wisemem-agent",
        description="Opt-in Wise Memory companion for coding-agent hooks, sync and model-upgrade planning.",
    )
    root.add_argument("--version", action="version", version=f"wisemem-agent {__version__}")
    root.add_argument("--store", type=Path, default=Path("sim-log"), help="directory of attempt files (default: ./sim-log)")
    sub = root.add_subparsers(dest="command", required=True)

    pe = sub.add_parser("pre-edit", help="read-only pre-edit context lookup for coding-agent hooks")
    pe.add_argument("--file", action="append", default=[], help="explicit repository path(s) to look up")
    pe.add_argument("--repo-root", type=Path, default=None, help="repository root used to contain paths (default: cwd)")
    pe.add_argument("--output", choices=("text", "claude-hook-json", "json"), default="text")
    pe.add_argument("--fail-open", action="store_true", help="log errors to stderr and exit 0 so editor hooks never block")

    hc = sub.add_parser("hook-config", help="print (or explicitly write) opt-in hook/MCP config for a coding agent")
    hc.add_argument("--target", choices=("claude-code", "codex"), default="claude-code")
    hc.add_argument("--no-fail-open", action="store_true", help="omit --fail-open from generated Claude Code hook")
    hc.add_argument("--write", type=Path, default=None, help="explicitly merge Claude Code snippet into this settings JSON file")

    sy = sub.add_parser("sync", help="additive bidirectional sync with a wisemem-server remote")
    sy.add_argument("--remote", required=True, help="base URL of wisemem-server (https://, or http:// on loopback)")
    sy.add_argument("--token-env", default="WISEMEM_TOKEN", help="environment variable holding bearer token (default: WISEMEM_TOKEN)")
    sy.add_argument("--direction", choices=("both", "push", "pull"), default="both")
    sy.add_argument("--dry-run", action="store_true", help="compute sync actions without writing locally or remotely")
    sy.add_argument("--allow-insecure-http", action="store_true", help="allow plain http:// to non-loopback remotes")
    sy.add_argument("--use-env-proxy", action="store_true", help="honour HTTP(S)_PROXY environment variables")
    sy.add_argument("--timeout", type=float, default=15.0, help="per-request network timeout in seconds (default: 15)")
    sy.add_argument("--output", choices=("text", "json"), default="text")

    up = sub.add_parser("upgrade-plan", help="build a re-verification checklist against an explicit measured reference attempt")
    up.add_argument("--reference", required=True, metavar="ATTEMPT", help="measured attempt id representing the target setting")
    up.add_argument("--evaluator", default=None, help="optional evaluator id filter for measured attempts")
    up.add_argument("--output", choices=("text", "markdown", "json"), default="text")
    return root


def _format_sync_text(result: dict) -> str:
    lines = [
        f"# Wise Memory Sync ({result['direction']}{' dry-run' if result['dry_run'] else ''})",
        f"remote: {result['remote']}",
        f"pushed: {len(result['pushed'])}, pulled: {len(result['pulled'])}, "
        f"upgraded remote: {len(result['upgraded_remote'])}, upgraded local: {len(result['upgraded_local'])}, "
        f"unchanged: {len(result['unchanged'])}, conflicts: {len(result['conflicts'])}",
        result["note"],
    ]
    for conflict in result["conflicts"]:
        lines.append(f"CONFLICT {conflict['id']} ({conflict['side']}): {conflict['reason']}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "pre-edit":
            stdin_text = None if args.file else (None if sys.stdin.isatty() else sys.stdin.read(256 * 1024 + 1))
            try:
                res = pre_edit(args.store, files=args.file, stdin_text=stdin_text, repo_root=args.repo_root)
            except (SimError, OSError) as exc:
                print(f"wisemem-agent: {exc}", file=sys.stderr)
                return 0 if args.fail_open else 2
            if args.output == "json":
                sys.stdout.write(json.dumps(res, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            elif args.output == "claude-hook-json":
                out = format_claude_hook_output(res)
                if out:
                    sys.stdout.write(out)
            else:
                if res["context"]:
                    sys.stdout.write(res["context"])
            return 0

        if args.command == "hook-config":
            snippet = build_hook_config(target=args.target, store=str(args.store), fail_open=not args.no_fail_open)
            if args.write is not None:
                written = write_hook_config(args.write, snippet)
                sys.stdout.write(json.dumps(written, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(json.dumps(snippet, indent=2, ensure_ascii=False) + "\n")
            return 0

        if args.command == "sync":
            result = sync_store(
                args.store,
                remote=args.remote,
                token_env=args.token_env,
                direction=args.direction,
                dry_run=args.dry_run,
                allow_insecure_http=args.allow_insecure_http,
                use_env_proxy=args.use_env_proxy,
                timeout=args.timeout,
            )
            if args.output == "json":
                sys.stdout.write(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(_format_sync_text(result))
            return 0 if result["ok"] else 1

        if args.command == "upgrade-plan":
            plan = build_upgrade_plan(args.store, reference_id=args.reference, evaluator=args.evaluator)
            if args.output == "json":
                sys.stdout.write(json.dumps(plan, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            elif args.output == "markdown":
                sys.stdout.write(format_upgrade_plan_markdown(plan))
            else:
                sys.stdout.write(format_upgrade_plan_text(plan))
            return 0

        raise SimError(f"unknown command: {args.command}")  # pragma: no cover
    except (SimError, OSError) as exc:
        print(f"wisemem-agent: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
