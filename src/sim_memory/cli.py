"""``sim-mem``: write a prediction, record what the test measured, print the log.

    sim-mem predict --problem <slug> --what "<the change>" --file <path> --predict <case> [--predict <case> ...]
    sim-mem amend <attempt> [--problem <slug>] [--what "..."] [--file <path> ...] [--predict <case> ...]
    sim-mem withdraw <attempt>
    sim-mem measure <attempt> --results <with the change> --baseline <without it> [--format eval-json|junit] (--kept | --dropped)
    sim-mem view [--problem <slug>]

This code writes only inside ``--store`` (default: ``sim-log`` in the current directory).  It creates that one
directory and nothing above it, and reads only the store and the two results files named in ``measure``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .core import SimError, amend, measure, predict, unmeasured, view, withdraw
from .readers import read_eval_json, read_junit


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="sim-mem", description="An experiment log for changes measured by a test.")
    root.add_argument("--version", action="version", version=f"sim-mem {__version__}")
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
    return root


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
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
            if args.format == "junit":
                reading = read_junit(args.results, args.baseline, benchmark=args.benchmark, revision=args.revision,
                                     baseline_revision=args.baseline_revision)
            elif args.benchmark or args.revision or args.baseline_revision:
                raise SimError("--benchmark, --revision and --baseline-revision are for --format junit; an eval-json document states its own")
            else:
                reading = read_eval_json(args.results, args.baseline)
            attempt = measure(args.store, args.attempt, reading=reading, kept=args.kept, note=args.note)
            sys.stdout.write(view(args.store, problem=attempt["problem"]))
        else:
            sys.stdout.write(view(args.store, problem=args.problem))
    except (SimError, OSError) as error:
        print(f"sim-mem: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
