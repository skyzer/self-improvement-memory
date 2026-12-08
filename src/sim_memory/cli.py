"""Command-line interface (`sim-mem`) for Self-Improvement Memory."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .core import SIMError, SIMStore, resolve_store_dir
from .ingesters import (
    parse_eval_json,
    parse_pytest_junit,
    parse_replay_pack_results,
    parse_workflow_decision_replay,
)
from .migrate import migrate_claude_memory_dir, migrate_hermes_curator_ledger


def _store_from_args(args: argparse.Namespace) -> SIMStore:
    store_dir = resolve_store_dir(
        explicit_store=getattr(args, "store", None),
        workspace=getattr(args, "workspace", None),
    )
    public_safe = not bool(getattr(args, "allow_private_prose", False))
    return SIMStore(store_dir, public_safe=public_safe)


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))


def cmd_init(args: argparse.Namespace) -> int:
    store = _store_from_args(args)
    ledger = store.init(
        domain=args.domain,
        benchmark=args.benchmark,
        model=args.model,
        provider=args.provider,
    )
    _print_json({"store_dir": str(store.store_dir), "ledger_id": ledger["ledger_id"]})
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    store = _store_from_args(args)
    store.init()
    env = store.propose(
        problem_id=args.problem,
        problem_name=args.new_problem,
        what=args.what,
        files=args.file or [],
        predicted=args.predict,
        benchmark_id=args.benchmark,
        evaluator_id=args.evaluator,
        candidate_ref=args.candidate,
        baseline_ref=args.baseline or "",
        patch_sha256=args.patch_sha256 or "",
        round_num=args.round,
        run_id=args.run_id or "",
        domain=args.domain or "",
        model=args.model or "",
        provider=args.provider or "",
        harness=args.harness or "",
        sample=args.sample or "",
        supersedes_attempt_uuid=args.supersedes,
    )
    _print_json(env)
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    store = _store_from_args(args)
    fmt = args.format
    if fmt == "replay-pack":
        outcome = parse_replay_pack_results(
            args.artifact,
            baseline_path=args.baseline_artifact,
            candidate_content_sha256=args.candidate_content_sha256 or "",
            model=args.model or "",
            provider=args.provider or "",
            domain=args.domain or "voice_replay",
            harness=args.harness or "skysay_replay_pack",
        )
    elif fmt == "workflow-replay":
        outcome = parse_workflow_decision_replay(
            args.artifact,
            benchmark_id=args.benchmark or "workflow_decision_replay",
            candidate_ref=args.candidate or "",
            baseline_ref=args.baseline_ref or "",
            corpus_sha256=args.corpus_sha256 or "",
            baseline_corpus_sha256=args.baseline_corpus_sha256 or "",
            baseline_path=args.baseline_artifact,
            pass_threshold=args.pass_threshold,
            regression_drop_threshold=args.regression_drop_threshold,
            provider=args.provider or "google",
            domain=args.domain or "workflow_decision",
            harness=args.harness or "workflow_decision_replay",
        )
    elif fmt == "pytest-junit":
        if not args.benchmark or not args.candidate:
            raise SIMError("--benchmark and --candidate are required for pytest-junit ingestion")
        outcome = parse_pytest_junit(
            args.artifact,
            benchmark_id=args.benchmark,
            candidate_ref=args.candidate,
            baseline_ref=args.baseline_ref or "",
            baseline_xml_path=args.baseline_artifact,
            evaluator_id=args.evaluator or "pytest.junit",
            model=args.model or "",
            provider=args.provider or "",
            domain=args.domain or "coding",
            harness=args.harness or "",
        )
    elif fmt == "eval-json":
        outcome = parse_eval_json(args.artifact, baseline_path=args.baseline_artifact)
    else:
        raise SIMError(f"unsupported format: {fmt!r}")

    res = store.record_evaluated_outcome(
        proposal_id=args.proposal,
        outcome=outcome,
        accepted=args.accepted,
    )
    _print_json(res)
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    store = _store_from_args(args)
    if args.problem_only:
        rendered = store.render_problem_only(max_chars=args.max_chars)
    else:
        rendered = store.render(
            mode=args.mode,
            max_chars=args.max_chars,
            include_guidance=not args.no_guidance,
        )
    if args.json:
        _print_json(rendered)
    else:
        sys.stdout.write(rendered["text"])
    return 0


def cmd_carry(args: argparse.Namespace) -> int:
    src = _store_from_args(args)
    dst = SIMStore(Path(args.dest).expanduser().resolve(), public_safe=src.public_safe)
    res = src.carry_to(
        dst,
        into_domain=args.into_domain,
        into_benchmark=args.into_benchmark,
        into_model=args.into_model,
        into_provider=args.into_provider or "",
    )
    _print_json(res)
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    store = _store_from_args(args)
    merged = store.merge_problems(args.source_id, args.target_id)
    _print_json({"merged_into": merged["id"], "attempts": len(merged["attempts"])})
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    store = _store_from_args(args)
    _print_json(store.audit())
    return 0


def cmd_directive(args: argparse.Namespace) -> int:
    store = _store_from_args(args)
    store.init()
    if args.directive_cmd == "set":
        entry = store.upsert_directive(
            scope=args.scope,
            category=args.category,
            summary=args.summary,
            source=args.source,
            supersedes=args.supersedes,
        )
        _print_json(entry)
        return 0
    if args.directive_cmd == "list":
        rows = store.list_directives(scope=args.scope, active_only=not args.all)
        _print_json({"count": len(rows), "directives": rows})
        return 0
    raise SIMError(f"unknown directive subcommand: {args.directive_cmd}")


def cmd_migrate(args: argparse.Namespace) -> int:
    store = _store_from_args(args)
    if args.kind == "claude-memory":
        manifest = migrate_claude_memory_dir(
            args.source,
            store,
            scope=args.scope,
            manifest_out=args.manifest_out,
            max_directives=args.max_directives,
        )
        _print_json({k: v for k, v in manifest.items() if k != "entries"})
        return 0
    if args.kind == "hermes-curator":
        manifest = migrate_hermes_curator_ledger(
            args.source,
            store,
            manifest_out=args.manifest_out,
        )
        _print_json({k: v for k, v in manifest.items() if k != "entries"})
        return 0
    raise SIMError(f"unsupported migrate kind: {args.kind}")


def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="sim-mem", description="Self-Improvement Memory (arXiv:2611.18856v1) CLI")
    root.add_argument("--store", help="Explicit SIM store directory path")
    root.add_argument("--workspace", help="Canonical workspace directory (resolves git common-dir/.sim)")
    root.add_argument("--allow-private-prose", action="store_true", help="Relax public-safe prose validation for local-only stores")

    sub = root.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize a SIM store")
    p_init.add_argument("--domain", default="")
    p_init.add_argument("--benchmark", default="")
    p_init.add_argument("--model", default="")
    p_init.add_argument("--provider", default="")
    p_init.set_defaults(func=cmd_init)

    p_prop = sub.add_parser("propose", help="Commit an immutable pre-evaluation hypothesis envelope")
    p_prop.add_argument("--problem", help="Existing problem ID (e.g. P1)")
    p_prop.add_argument("--new-problem", help="Root-cause hypothesis text for a new/exact-matched problem")
    p_prop.add_argument("--what", required=True, help="Concise edit description and rationale")
    p_prop.add_argument("--file", action="append", default=[], help="Relative repo file touched (repeatable)")
    p_prop.add_argument("--predict", action="append", required=True, help="Case/judge/test ID predicted to pass (repeatable)")
    p_prop.add_argument("--benchmark", required=True, help="Benchmark/pack ID")
    p_prop.add_argument("--evaluator", required=True, help="Evaluator identity")
    p_prop.add_argument("--candidate", required=True, help="Candidate revision/tag")
    p_prop.add_argument("--baseline", default="", help="Baseline revision/tag")
    p_prop.add_argument("--patch-sha256", default="")
    p_prop.add_argument("--round", type=int, default=1)
    p_prop.add_argument("--run-id", default="")
    p_prop.add_argument("--domain", default="")
    p_prop.add_argument("--model", default="")
    p_prop.add_argument("--provider", default="")
    p_prop.add_argument("--harness", default="")
    p_prop.add_argument("--sample", default="")
    p_prop.add_argument("--supersedes", default=None, help="Prior attempt_uuid superseded if accepted")
    p_prop.set_defaults(func=cmd_propose)

    p_ing = sub.add_parser("ingest", help="Ingest an objective evaluator artifact for a pre-committed proposal")
    p_ing.add_argument("--proposal", required=True, help="Proposal ID (e.g. PROP-1)")
    p_ing.add_argument("--format", required=True, choices=["replay-pack", "workflow-replay", "pytest-junit", "eval-json"])
    p_ing.add_argument("--artifact", required=True, help="Path to evaluator output artifact")
    p_ing.add_argument("--baseline-artifact", default=None, help="Optional baseline artifact for regression checks")
    p_ing.add_argument("--accepted", action="store_true", help="Mark candidate as selected/kept by selector")
    p_ing.add_argument("--rejected", dest="accepted", action="store_false", help="Mark candidate as rejected")
    p_ing.set_defaults(accepted=True)
    p_ing.add_argument("--benchmark", default="")
    p_ing.add_argument("--evaluator", default="")
    p_ing.add_argument("--candidate", default="")
    p_ing.add_argument("--baseline-ref", default="")
    p_ing.add_argument("--candidate-content-sha256", default="")
    p_ing.add_argument("--corpus-sha256", default="")
    p_ing.add_argument("--baseline-corpus-sha256", default="")
    p_ing.add_argument("--pass-threshold", type=float, default=0.8)
    p_ing.add_argument("--regression-drop-threshold", type=float, default=0.2)
    p_ing.add_argument("--domain", default="")
    p_ing.add_argument("--model", default="")
    p_ing.add_argument("--provider", default="")
    p_ing.add_argument("--harness", default="")
    p_ing.set_defaults(func=cmd_ingest)

    p_ren = sub.add_parser("render", help="Render SIM context for proposer/selector prompts")
    p_ren.add_argument("--mode", default="paper", choices=["paper", "full", "audit"])
    p_ren.add_argument("--problem-only", action="store_true", help="Render Problem-Only Memory ablation")
    p_ren.add_argument("--max-chars", type=int, default=24000)
    p_ren.add_argument("--no-guidance", action="store_true")
    p_ren.add_argument("--json", action="store_true")
    p_ren.set_defaults(func=cmd_render)

    p_carry = sub.add_parser("carry", help="Carry verified SIM ledger into a new model/benchmark store")
    p_carry.add_argument("--dest", required=True, help="Destination SIM store directory")
    p_carry.add_argument("--into-domain", required=True)
    p_carry.add_argument("--into-benchmark", required=True)
    p_carry.add_argument("--into-model", required=True)
    p_carry.add_argument("--into-provider", default="")
    p_carry.set_defaults(func=cmd_carry)

    p_merge = sub.add_parser("merge", help="Deterministically merge source problem ID into target problem ID")
    p_merge.add_argument("source_id")
    p_merge.add_argument("target_id")
    p_merge.set_defaults(func=cmd_merge)

    p_audit = sub.add_parser("audit", help="Inspect SIM health, pending proposals, regressions, and quarantine")
    p_audit.set_defaults(func=cmd_audit)

    p_dir = sub.add_parser("directive", help="Manage compact operational directives (separate from SIM ledger)")
    dsub = p_dir.add_subparsers(dest="directive_cmd", required=True)
    d_set = dsub.add_parser("set", help="Upsert an operational directive")
    d_set.add_argument("--scope", required=True)
    d_set.add_argument("--category", required=True, choices=["fact", "preference", "constraint", "decoy"])
    d_set.add_argument("--summary", required=True)
    d_set.add_argument("--source", required=True)
    d_set.add_argument("--supersedes", default=None)
    d_set.set_defaults(func=cmd_directive)
    d_list = dsub.add_parser("list", help="List directives")
    d_list.add_argument("--scope", default=None)
    d_list.add_argument("--all", action="store_true")
    d_list.set_defaults(func=cmd_directive)

    p_mig = sub.add_parser("migrate", help="Non-destructively migrate legacy memory sources with SHA-256 manifest")
    p_mig.add_argument("--kind", required=True, choices=["claude-memory", "hermes-curator"])
    p_mig.add_argument("--source", required=True)
    p_mig.add_argument("--scope", default="default")
    p_mig.add_argument("--manifest-out", required=True)
    p_mig.add_argument("--max-directives", type=int, default=60)
    p_mig.set_defaults(func=cmd_migrate)

    return root


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"sim-mem error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
