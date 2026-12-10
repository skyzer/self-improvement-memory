"""``wisemem``: write a prediction, record what the test measured, query why, check, audit, tldr and scan repos.

    wisemem predict --problem <slug> --what "<the change>" --file <path> --predict <case> [--predict <case> ...]
    wisemem amend <attempt> [--problem <slug>] [--what "..."] [--file <path> ...] [--predict <case> ...]
    wisemem withdraw <attempt>
    wisemem measure <attempt> --results <with the change> --baseline <without it> [--format eval-json|junit] (--kept | --dropped)
    wisemem view [--problem <slug>]
    wisemem why [--file <path> ...] [--case <case> ...] [--problem <slug>] [--output text|markdown|json]
    wisemem check <attempt> [--results <with> --baseline <without> [--format eval-json|junit]] [--fail-on-...] [--output text|markdown|json]
    wisemem audit [--reference <attempt>] [--evaluator <id>] [--output text|markdown|json]
    wisemem tldr [--file <path> ...] [--case <case> ...] [--problem <slug>] [--evaluator <id>] [--output text|markdown|json]
    wisemem scan [--repo <path>] [--max-commits <n>] [--top <n>] [--output text|markdown|json]

This code writes only inside ``--store`` (default: ``sim-log`` in the current directory).  It creates that one
directory and nothing above it; ``scan`` is strictly read-only on ``--repo`` and writes zero files anywhere.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .analysis import (
    audit,
    check_attempt,
    format_audit_markdown,
    format_audit_text,
    format_check_markdown,
    format_check_text,
    format_tldr_markdown,
    format_tldr_text,
    format_why_markdown,
    format_why_text,
    tldr,
    why,
)
from .core import SimError, amend, load_attempts, measure, predict, unmeasured, view, withdraw
from .readers import read_eval_json, read_junit
from .scan import format_scan_markdown, format_scan_text, scan_repo


def _program_name(prog: str | None = None) -> str:
    return prog or "wisemem"


def _emit(payload: dict, output: str, *, text_fn, md_fn) -> None:
    if output == "json":
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n")
    elif output == "markdown":
        sys.stdout.write(md_fn(payload))
    else:
        sys.stdout.write(text_fn(payload))


def parser(prog: str = "wisemem") -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog=prog, description="Wise Memory — Self-Improvement Memory: an experiment log for changes measured by a test.")
    root.add_argument("--version", action="version", version=f"{prog} {__version__}")
    root.add_argument("--store", type=Path, default=Path("sim-log"), help="directory of attempt files (default: ./sim-log)")
    commands = root.add_subparsers(dest="command", required=True)

    write = commands.add_parser("predict", help="write down a change and what it is expected to fix")
    write.add_argument("--problem", required=True, help="slug shared by every attempt at the same problem")
    write.add_argument("--what", required=True, help="the change, in a sentence")
    write.add_argument("--file", action="append", default=[], help="a repository path the change touches")
    write.add_argument("--predict", action="append", required=True, metavar="CASE", help="a case expected to turn pass")

    fix = commands.add_parser("amend", help="correct a prediction that is not measured yet")
    fix.add_argument("attempt")
    fix.add_argument("--problem")
    fix.add_argument("--what")
    fix.add_argument("--file", action="append", help="replaces the list of paths")
    fix.add_argument("--predict", action="append", metavar="CASE", help="replaces the list of predicted cases")

    commands.add_parser("withdraw", help="remove a prediction that is not measured yet").add_argument("attempt")

    fill = commands.add_parser("measure", help="compute what the test measured, and state what was decided")
    fill.add_argument("attempt")
    fill.add_argument("--results", required=True, type=Path, help="the run with the change")
    fill.add_argument("--baseline", required=True, type=Path, help="the run without it")
    fill.add_argument("--format", choices=("eval-json", "junit"), default="eval-json")
    decision = fill.add_mutually_exclusive_group(required=True)
    decision.add_argument("--kept", dest="kept", action="store_true", help="the change stays in the tree")
    decision.add_argument("--dropped", dest="kept", action="store_false", help="the change was abandoned")
    fill.add_argument("--note", default="", help="why it was kept or dropped")
    fill.add_argument("--benchmark", default="", help="junit: a name for the test suite")
    fill.add_argument("--revision", default="", help="junit: the revision that was measured")
    fill.add_argument("--baseline-revision", default="", help="junit: the revision of the baseline run")

    commands.add_parser("view", help="print the log").add_argument("--problem", default="")

    lookup = commands.add_parser("why", help="query recorded attempts touching a file, case or problem")
    lookup.add_argument("--file", action="append", default=[], help="a repository path to look up")
    lookup.add_argument("--case", action="append", default=[], metavar="CASE", help="a case name to look up")
    lookup.add_argument("--problem", default=None, help="a problem slug to look up")
    lookup.add_argument("--output", choices=("text", "markdown", "json"), default="text")

    check = commands.add_parser("check", help="read-only check of an attempt against optional policy gates")
    check.add_argument("attempt")
    check.add_argument("--results", type=Path, default=None, help="live mode: the run with the change (read-only)")
    check.add_argument("--baseline", type=Path, default=None, help="live mode: the run without it (read-only)")
    check.add_argument("--format", choices=("eval-json", "junit"), default=None, help="live mode: input format (default: eval-json)")
    check.add_argument("--benchmark", default="", help="live junit mode: a name for the test suite")
    check.add_argument("--revision", default="", help="live junit mode: the revision that was measured")
    check.add_argument("--baseline-revision", default="", help="live junit mode: the revision of the baseline run")
    check.add_argument("--fail-on-regression", action="store_true", help="exit 1 if any case regressed")
    check.add_argument("--fail-on-missed", action="store_true", help="exit 1 if any predicted case missed")
    check.add_argument("--fail-on-late-prediction", action="store_true", help="exit 1 if prediction clock time is after results time")
    check.add_argument("--fail-on-unmeasured", action="store_true", help="exit 1 if attempt has neither recorded nor live measurement")
    check.add_argument("--fail-on-kept-without-fix", action="store_true", help="exit 1 if recorded kept=true with 0 predicted cases fixed")
    check.add_argument("--output", choices=("text", "markdown", "json"), default="text")

    aud = commands.add_parser("audit", help="read-only audit of setting drift, flags, unmeasured predictions and dropped attempts")
    aud.add_argument("--reference", default=None, metavar="ATTEMPT", help="explicit measured attempt id to compare settings against")
    aud.add_argument("--evaluator", default=None, help="filter measured sections to one evaluator id")
    aud.add_argument("--output", choices=("text", "markdown", "json"), default="text")

    brief = commands.add_parser("tldr", help="laconic before/after percentage & metric delta summary of measured attempts")
    brief.add_argument("--file", action="append", default=[], help="filter to attempts touching this repository path")
    brief.add_argument("--case", action="append", default=[], metavar="CASE", help="filter to attempts touching this case name")
    brief.add_argument("--problem", default=None, help="filter to one problem slug")
    brief.add_argument("--evaluator", default=None, help="filter measured attempts to one evaluator id")
    brief.add_argument("--output", choices=("text", "markdown", "json"), default="text")

    sc = commands.add_parser("scan", help="read-only Day-1 git history scan for reverts, repeat-fix hotspots, model churn and test runners")
    sc.add_argument("--repo", type=Path, default=Path("."), help="git repository path to scan read-only (default: .)")
    sc.add_argument("--max-commits", type=int, default=1000, help="maximum non-merge commits to inspect (default: 1000)")
    sc.add_argument("--top", type=int, default=10, help="maximum hotspot files and recent reverts to list (default: 10)")
    sc.add_argument("--output", choices=("text", "markdown", "json"), default="text")
    return root


def _read_pair(
    results: Path,
    baseline: Path,
    *,
    fmt: str,
    benchmark: str,
    revision: str,
    baseline_revision: str,
) -> dict:
    if fmt == "junit":
        return read_junit(results, baseline, benchmark=benchmark, revision=revision, baseline_revision=baseline_revision)
    if benchmark or revision or baseline_revision:
        raise SimError("--benchmark, --revision and --baseline-revision are for --format junit; an eval-json document states its own")
    return read_eval_json(results, baseline)


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> int:
    name = _program_name(prog)
    args = parser(prog=name).parse_args(argv)
    try:
        if args.command == "predict":
            print(predict(args.store, problem=args.problem, what=args.what, files=args.file, predicted=args.predict)["id"])
        elif args.command == "amend":
            amend(args.store, args.attempt, problem=args.problem, what=args.what, files=args.file, predicted=args.predict)
            sys.stdout.write(view(args.store))
        elif args.command == "withdraw":
            withdraw(args.store, args.attempt)
        elif args.command == "measure":
            unmeasured(args.store, args.attempt)  # before any results file is opened
            reading = _read_pair(
                args.results,
                args.baseline,
                fmt=args.format,
                benchmark=args.benchmark,
                revision=args.revision,
                baseline_revision=args.baseline_revision,
            )
            attempt = measure(args.store, args.attempt, reading=reading, kept=args.kept, note=args.note)
            sys.stdout.write(view(args.store, problem=attempt["problem"]))
        elif args.command == "view":
            sys.stdout.write(view(args.store, problem=args.problem))
        elif args.command == "why":
            report = why(args.store, files=args.file, cases=args.case, problem=args.problem)
            _emit(report, args.output, text_fn=format_why_text, md_fn=format_why_markdown)
        elif args.command == "check":
            live_args = (args.results is not None, args.baseline is not None)
            if any(live_args) and not all(live_args):
                raise SimError("--results and --baseline must be given together")
            live = all(live_args)
            if not live and (args.format is not None or args.benchmark or args.revision or args.baseline_revision):
                raise SimError("--format, --benchmark, --revision and --baseline-revision require both --results and --baseline")
            # Validate attempt existence (and unmeasured status in live mode) before opening any results file.
            attempts = load_attempts(args.store)
            found = [item for item in attempts if item["id"] == args.attempt]
            if not found:
                raise SimError(f"no attempt {args.attempt} in {args.store}")
            if live and found[0]["measured"] is not None:
                raise SimError(
                    f"{args.attempt} is already measured in {args.store}; omit --results and --baseline to check the recorded attempt"
                )
            gates = [
                gate
                for gate, enabled in (
                    ("regression", args.fail_on_regression),
                    ("missed", args.fail_on_missed),
                    ("late_prediction", args.fail_on_late_prediction),
                    ("unmeasured", args.fail_on_unmeasured),
                    ("kept_without_fix", args.fail_on_kept_without_fix),
                )
                if enabled
            ]
            # Validate gate applicability before opening results files in live mode too (e.g. kept-without-fix in live mode).
            if live and "kept_without_fix" in gates:
                raise SimError(
                    f"--fail-on-kept-without-fix requires a recorded decision in the store, but {args.attempt} is in live state"
                )
            reading = (
                _read_pair(
                    args.results,
                    args.baseline,
                    fmt=args.format or "eval-json",
                    benchmark=args.benchmark,
                    revision=args.revision,
                    baseline_revision=args.baseline_revision,
                )
                if live
                else None
            )
            report = check_attempt(args.store, args.attempt, reading=reading, gates=gates)
            _emit(report, args.output, text_fn=format_check_text, md_fn=format_check_markdown)
            return 0 if report["gates"]["passed"] else 1
        elif args.command == "audit":
            report = audit(args.store, reference_id=args.reference, evaluator=args.evaluator)
            _emit(report, args.output, text_fn=format_audit_text, md_fn=format_audit_markdown)
        elif args.command == "tldr":
            report = tldr(args.store, files=args.file, cases=args.case, problem=args.problem, evaluator=args.evaluator)
            _emit(report, args.output, text_fn=format_tldr_text, md_fn=format_tldr_markdown)
        elif args.command == "scan":
            report = scan_repo(args.repo, max_commits=args.max_commits, top=args.top)
            _emit(report, args.output, text_fn=format_scan_text, md_fn=format_scan_markdown)
        else:  # pragma: no cover
            raise SimError(f"unknown command: {args.command}")
    except (SimError, OSError) as error:
        print(f"{name}: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
