"""Eval-output converters to strict ``sim.eval_result.v2`` documents (``wisemem-convert``).

Explicit filesystem authority & trust boundary:
- Reads only ``--input`` (regular file, no-follow traversal, <= 16 MiB) and
  writes atomically ONLY to ``--output`` via a private ``0o700`` staging
  directory on the same filesystem so other local users cannot modify staged
  bytes between descriptor validation and atomic replacement.
- Processes running under the *same* UID with write access to ``--output``'s
  parent directory remain inside the local user's trust boundary.
- Rejects input/output aliasing (by inode), duplicate JSON object keys,
  duplicate cases, non-finite numbers (``NaN`` / ``Infinity`` / overflow),
  booleans inside numeric score fields, and missing/null/unknown statuses.
- Validates the exact staged bytes via ``wisemem.readers._parse_eval_document_bytes``
  on the open descriptor before atomic publication.
"""

from __future__ import annotations

import argparse
import csv
import errno
import hashlib
import io
import json
import math
import os
import re
import stat
import sys
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from wisemem import __version__
from wisemem.core import FAIL, MAX_METRIC_VALUE, PASS, SKIP, STATUSES, SimError, _open_dir_chain
from wisemem.readers import EVAL_SCHEMA, _parse_eval_document_bytes

MAX_INPUT_BYTES = 16 * 1024 * 1024
_NOFOLLOW_READ = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_NOFOLLOW_TMP = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


def _strict_json_loads(raw: str) -> Any:
    def no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"duplicate JSON key: {key!r}")
            out[key] = value
        return out

    def no_const(token: str) -> Any:
        raise ValueError(f"non-standard JSON constant: {token}")

    def finite_float(token: str) -> float:
        val = float(token)
        if not math.isfinite(val):
            raise ValueError(f"non-finite JSON number: {token}")
        return val

    return json.loads(raw, object_pairs_hook=no_dupes, parse_constant=no_const, parse_float=finite_float)


def _lookup_field(row: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    """Resolve a literal key or dot-separated nested object key without coercing types."""

    if path in row:
        return True, row[path]
    cur: Any = row
    for part in path.split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _parse_kv_pairs(pairs: Sequence[str], *, flag: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in pairs:
        if "=" not in item:
            raise SimError(f"{flag} expects key=value (got {item!r})")
        key, val = item.split("=", 1)
        if key in out:
            raise SimError(f"duplicate key {key!r} in {flag}")
        out[key] = val
    return out


def _parse_metric_pairs(pairs: Sequence[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for item in pairs:
        if "=" not in item:
            raise SimError(f"--metric expects key=number (got {item!r})")
        key, raw_val = item.split("=", 1)
        if key in out:
            raise SimError(f"duplicate key {key!r} in --metric")
        try:
            num = float(raw_val)
        except ValueError as exc:
            raise SimError(f"--metric {key!r} value must be a finite non-negative number (got {raw_val!r})") from exc
        if not math.isfinite(num) or num < 0 or num > MAX_METRIC_VALUE:
            raise SimError(f"--metric {key!r} value must be a finite number in 0..{MAX_METRIC_VALUE:g} (got {raw_val!r})")
        out[key] = num
    return out


def _score_to_status(val: Any, *, field: str, threshold: float, direction: str) -> str:
    if type(val) is bool or not isinstance(val, (int, float)):
        raise SimError(f"score field {field!r} must be a finite number (not bool/null/string); got {val!r}")
    num = float(val)
    if not math.isfinite(num):
        raise SimError(f"score field {field!r} must be finite (got {val!r})")
    passed = (num >= threshold) if direction == "gte" else (num <= threshold)
    return PASS if passed else FAIL


def _extract_row_status(
    row: Mapping[str, Any],
    *,
    status_field: str | None,
    passed_field: str | None,
    score_field: str | None,
    threshold: float | None,
    direction: str,
    csv_mode: bool = False,
) -> str:
    if status_field is not None:
        present, val = _lookup_field(row, status_field)
        if not present or type(val) is not str or val not in STATUSES:
            raise SimError(f"status field {status_field!r} must be one of 'pass', 'fail', 'skip' (got {val!r})")
        return val
    if passed_field is not None:
        present, val = _lookup_field(row, passed_field)
        if csv_mode:
            if not present or type(val) is not str or val.lower() not in ("true", "false"):
                raise SimError(f"CSV passed field {passed_field!r} must be 'true' or 'false' (got {val!r})")
            return PASS if val.lower() == "true" else FAIL
        if not present or type(val) is not bool:
            raise SimError(f"passed field {passed_field!r} must be a JSON boolean true/false (got {val!r})")
        return PASS if val else FAIL
    if score_field is not None:
        assert threshold is not None
        present, val = _lookup_field(row, score_field)
        if not present:
            raise SimError(f"missing score field {score_field!r}")
        if csv_mode:
            if type(val) is not str or not val.strip():
                raise SimError(f"CSV score field {score_field!r} must be a finite number (got {val!r})")
            try:
                val = float(val)
            except ValueError as exc:
                raise SimError(f"CSV score field {score_field!r} is not a number: {val!r}") from exc
        return _score_to_status(val, field=score_field, threshold=threshold, direction=direction)
    raise SimError("choose one scoring mode: --status-field, --passed-field or --score-field")  # pragma: no cover


def _parse_case_map(raw_text: str) -> tuple[dict[str, str], dict[str, str]]:
    try:
        parsed = _strict_json_loads(raw_text)
    except (ValueError, RecursionError) as exc:
        raise SimError(f"input is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SimError("case-map input must be a JSON object")
    if "cases" in parsed and isinstance(parsed["cases"], dict):
        cases_obj = parsed["cases"]
        detail_obj = parsed.get("detail", {})
    else:
        cases_obj = parsed
        detail_obj = {}
    if not isinstance(cases_obj, dict) or not cases_obj:
        raise SimError("case-map input has no cases")
    if not isinstance(detail_obj, dict):
        raise SimError("case-map 'detail' field must be an object")
    cases: dict[str, str] = {}
    for name, status in cases_obj.items():
        if type(name) is not str or type(status) is not str or status not in STATUSES:
            raise SimError(f"case {name!r} must map to 'pass', 'fail' or 'skip' (got {status!r})")
        cases[name] = status
    detail: dict[str, str] = {}
    for k, v in detail_obj.items():
        if type(k) is not str or type(v) is not str:
            raise SimError(f"case-map detail entry for {k!r} must be a string share like '4/5'")
        detail[k] = v
    return cases, detail


def _parse_rows(
    raw_text: str,
    *,
    rows_key: str | None,
    case_field: str,
    status_field: str | None,
    passed_field: str | None,
    score_field: str | None,
    threshold: float | None,
    direction: str,
    detail_field: str | None,
) -> tuple[dict[str, str], dict[str, str]]:
    stripped = raw_text.strip()
    if not stripped:
        raise SimError("rows input is empty")
    rows: list[Any]
    if stripped.startswith("[") or stripped.startswith("{"):
        try:
            parsed = _strict_json_loads(stripped)
        except RecursionError as exc:
            raise SimError(f"rows input exceeds JSON nesting limit: {exc}") from exc
        except ValueError:
            # Fall back to JSONL (one JSON object per non-empty line).
            rows = []
            for lineno, line in enumerate(stripped.splitlines(), 1):
                line_s = line.strip()
                if not line_s:
                    continue
                try:
                    rows.append(_strict_json_loads(line_s))
                except (ValueError, RecursionError) as exc:
                    raise SimError(f"invalid JSONL on line {lineno}: {exc}") from exc
        else:
            if isinstance(parsed, list):
                rows = parsed
            elif isinstance(parsed, dict):
                if rows_key is None:
                    raise SimError("rows input is a JSON object; pass --rows-key <field> naming the array of rows")
                present, target = _lookup_field(parsed, rows_key)
                if not present or not isinstance(target, list):
                    raise SimError(f"--rows-key {rows_key!r} did not resolve to a JSON array")
                rows = target
            else:
                raise SimError("rows input must be a JSON array, JSON object with --rows-key, or JSONL")
    else:
        raise SimError("rows input must be JSON or JSONL")

    if not rows:
        raise SimError("rows input contains no rows")

    cases: dict[str, str] = {}
    detail: dict[str, str] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise SimError(f"row {index} is not a JSON object")
        present, case_val = _lookup_field(row, case_field)
        if not present or type(case_val) is not str:
            raise SimError(f"row {index}: case field {case_field!r} must be a string (got {case_val!r})")
        if case_val in cases:
            raise SimError(f"duplicate case name {case_val!r} at row {index}")
        cases[case_val] = _extract_row_status(
            row,
            status_field=status_field,
            passed_field=passed_field,
            score_field=score_field,
            threshold=threshold,
            direction=direction,
        )
        if detail_field is not None:
            d_present, d_val = _lookup_field(row, detail_field)
            if d_present and d_val is not None:
                if type(d_val) is not str:
                    raise SimError(f"row {index}: detail field {detail_field!r} must be a string share like '4/5'")
                detail[case_val] = d_val
    return cases, detail


def _parse_csv(
    raw_text: str,
    *,
    case_field: str,
    status_field: str | None,
    passed_field: str | None,
    score_field: str | None,
    threshold: float | None,
    direction: str,
    detail_field: str | None,
) -> tuple[dict[str, str], dict[str, str]]:
    reader = csv.DictReader(io.StringIO(raw_text))
    if not reader.fieldnames:
        raise SimError("CSV input has no header row")
    if len(reader.fieldnames) != len(set(reader.fieldnames)):
        raise SimError("CSV header contains duplicate column names")
    required_cols = [case_field]
    for col in (status_field, passed_field, score_field, detail_field):
        if col is not None:
            required_cols.append(col)
    for col in required_cols:
        if col not in reader.fieldnames:
            raise SimError(f"CSV header is missing configured column {col!r}")
    cases: dict[str, str] = {}
    detail: dict[str, str] = {}
    for index, row in enumerate(reader, 1):
        if None in row:
            raise SimError(f"CSV row {index} has more columns than header")
        for col in required_cols:
            if row.get(col) is None:
                raise SimError(f"CSV row {index} is missing configured column {col!r}")
        case_val = row.get(case_field)
        if type(case_val) is not str or not case_val:
            raise SimError(f"CSV row {index}: missing case name in {case_field!r}")
        if case_val in cases:
            raise SimError(f"duplicate case name {case_val!r} at CSV row {index}")
        cases[case_val] = _extract_row_status(
            row,
            status_field=status_field,
            passed_field=passed_field,
            score_field=score_field,
            threshold=threshold,
            direction=direction,
            csv_mode=True,
        )
        if detail_field is not None:
            d_val = row.get(detail_field, "")
            if d_val != "":
                detail[case_val] = d_val
    if not cases:
        raise SimError("CSV input contains no data rows")
    return cases, detail


def _aggregate_go_outcomes(outcomes: list[str]) -> tuple[str, str | None]:
    if len(outcomes) == 1:
        return outcomes[0], None
    passed = sum(1 for item in outcomes if item == PASS)
    status = FAIL if any(item == FAIL for item in outcomes) else (PASS if passed > 0 else SKIP)
    return status, f"{passed}/{len(outcomes)}"


def _parse_go_test(raw_text: str) -> tuple[dict[str, str], dict[str, str]]:
    """Parse complete ``go test -json`` NDJSON into stable package + test case statuses."""

    pkg_active: dict[str, int] = {}
    pkg_failed_tests: set[str] = set()
    open_tests: dict[tuple[str, str], int] = {}
    test_outcomes: dict[tuple[str, str], list[str]] = {}
    pkg_outcomes: dict[str, list[str]] = {}
    build_fail_imports: set[str] = set()
    accounted_build_fails: set[str] = set()

    for line_no, raw_line in enumerate(raw_text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = _strict_json_loads(line)
        except ValueError as exc:
            raise SimError(f"invalid JSON on go-test line {line_no}: {exc}") from exc
        if not isinstance(obj, dict):
            raise SimError(f"go-test line {line_no} must be a JSON object")
        action = obj.get("Action")
        pkg = obj.get("Package")
        if pkg is not None:
            if type(pkg) is not str or not pkg.strip():
                raise SimError(f"go-test line {line_no} has an invalid Package field")

        if action == "build-fail":
            imp = obj.get("ImportPath")
            if type(imp) is not str or not imp.strip():
                raise SimError(f"go-test line {line_no} 'build-fail' event is missing ImportPath")
            build_fail_imports.add(imp)
            continue

        if action == "start":
            if type(pkg) is not str or not pkg.strip():
                raise SimError(f"go-test line {line_no} 'start' event is missing Package")
            if pkg_active.get(pkg, 0) > 0:
                raise SimError(f"incomplete go-test stream: overlapping 'start' for package {pkg!r} on line {line_no}")
            pkg_active[pkg] = 1
            pkg_failed_tests.discard(pkg)
            continue

        if action == "run":
            if type(pkg) is not str or not pkg.strip():
                raise SimError(f"go-test line {line_no} 'run' event is missing Package")
            test = obj.get("Test")
            if type(test) is not str or not test.strip():
                raise SimError(f"go-test line {line_no} 'run' event is missing Test")
            if pkg_active.get(pkg, 0) <= 0:
                raise SimError(f"incomplete go-test stream: 'run' for package {pkg!r} without matching 'start' on line {line_no}")
            open_tests[(pkg, test)] = open_tests.get((pkg, test), 0) + 1
            continue

        if action not in STATUSES:
            if pkg is not None and action in ("output", "pause", "cont", "bench"):
                if pkg_active.get(pkg, 0) <= 0:
                    raise SimError(
                        f"incomplete go-test stream: {action!r} for package {pkg!r} without matching 'start' on line {line_no}"
                    )
            continue

        if type(pkg) is not str or not pkg.strip():
            raise SimError(f"go-test line {line_no} is missing a non-empty string Package")
        test = obj.get("Test")
        if test is not None:
            if type(test) is not str or not test.strip():
                raise SimError(f"go-test line {line_no} has an invalid Test field")
            if pkg_active.get(pkg, 0) <= 0:
                raise SimError(
                    f"incomplete go-test stream: terminal {action!r} for test {pkg}::{test} without matching package 'start' on line {line_no}"
                )
            if open_tests.get((pkg, test), 0) <= 0:
                raise SimError(
                    f"incomplete go-test stream: terminal {action!r} for test {pkg}::{test} without matching 'run' on line {line_no}"
                )
            test_outcomes.setdefault((pkg, test), []).append(action)
            if action == FAIL:
                pkg_failed_tests.add(pkg)
            open_tests[(pkg, test)] -= 1
        else:
            still_running = sorted(t for (p, t), count in open_tests.items() if p == pkg and count > 0)
            if still_running:
                raise SimError(
                    f"incomplete go-test stream: package {pkg!r} terminated while test(s) still running: {', '.join(still_running[:5])}"
                )
            failed_build = obj.get("FailedBuild")
            has_matching_build_fail = action == FAIL and (
                pkg in build_fail_imports
                or (isinstance(failed_build, str) and failed_build.strip() in build_fail_imports)
            )
            if pkg_active.get(pkg, 0) <= 0 and not has_matching_build_fail:
                raise SimError(
                    f"incomplete go-test stream: terminal {action!r} for package {pkg!r} without matching 'start' on line {line_no}"
                )
            if action == PASS and pkg in pkg_failed_tests:
                raise SimError(
                    f"inconsistent go-test stream: package {pkg!r} reported pass despite failing test(s) on line {line_no}"
                )
            pkg_outcomes.setdefault(pkg, []).append(action)
            pkg_active[pkg] = 0
            pkg_failed_tests.discard(pkg)
            if action == FAIL:
                accounted_build_fails.add(pkg)
                if isinstance(failed_build, str) and failed_build.strip():
                    accounted_build_fails.add(failed_build)

    unfinished_pkgs = sorted(p for p, active in pkg_active.items() if active > 0)
    if unfinished_pkgs:
        raise SimError(
            f"incomplete go-test stream: package(s) missing terminal pass/fail/skip event: {', '.join(unfinished_pkgs[:5])}"
        )
    unfinished_tests = sorted(f"{p}::{t}" for (p, t), count in open_tests.items() if count > 0)
    if unfinished_tests:
        raise SimError(
            f"incomplete go-test stream: test(s) started without terminal event: {', '.join(unfinished_tests[:5])}"
        )
    unaccounted_builds = sorted(build_fail_imports - accounted_build_fails)
    if unaccounted_builds:
        raise SimError(
            f"incomplete go-test stream: build-fail ImportPath(s) unaccounted for by terminal package fail: {', '.join(unaccounted_builds[:5])}"
        )

    cases: dict[str, str] = {}
    detail: dict[str, str] = {}
    # Always emit a stable package-level outcome for every package so TestMain/race failures
    # remain comparable against a healthy passing baseline.
    for pkg, outcomes in pkg_outcomes.items():
        status, share = _aggregate_go_outcomes(outcomes)
        cases[pkg] = status
        if share is not None:
            detail[pkg] = share
    for (pkg, test), outcomes in test_outcomes.items():
        name = f"{pkg}::{test}"
        if name in cases:
            raise SimError(f"duplicate go-test case name {name!r}")
        status, share = _aggregate_go_outcomes(outcomes)
        cases[name] = status
        if share is not None:
            detail[name] = share

    if not cases:
        raise SimError("go-test input contains no pass/fail/skip events")
    return cases, detail


_TAP_PLAN_RE = re.compile(r"^(?P<ind>[ ]*)1\.\.(?P<count>\d+)(?:\s+#.*)?\s*$")
_TAP_SUBTEST_RE = re.compile(r"^(?P<ind>[ ]*)#\s*Subtest:\s*(?P<name>.+?)\s*$")
_TAP_TEST_RE = re.compile(r"^(?P<ind>[ ]*)(?P<ok>not ok|ok)\s+\d+(?:\s*-\s*|\s+)(?P<rest>.+?)\s*$")
_TAP_DIRECTIVE_RE = re.compile(r"^(?P<desc>.*?)\s+#\s*(?P<kind>SKIP|TODO)(?:\s+.*)?$", re.IGNORECASE)
_TAP_YAML_START_RE = re.compile(r"^(?P<ind>[ ]*)---\s*$")
_TAP_YAML_END_RE = re.compile(r"^(?P<ind>[ ]*)\.\.\.\s*$")


def _parse_node_test_tap(raw_text: str) -> tuple[dict[str, str], dict[str, str]]:
    """Parse complete ``node --test --test-reporter=tap`` TAP v13/v14 output into leaf case statuses."""

    cases: dict[str, str] = {}
    # Stack entries: {"indent", "name", "observed_children", "planned_children", "had_failed_child"}
    stack: list[dict[str, Any]] = []
    yaml_indent: int | None = None
    top_observed = 0
    top_planned: int | None = None

    for line_no, raw_line in enumerate(raw_text.splitlines(), 1):
        if yaml_indent is not None:
            end_m = _TAP_YAML_END_RE.match(raw_line)
            if end_m and len(end_m.group("ind")) == yaml_indent:
                yaml_indent = None
            continue

        start_m = _TAP_YAML_START_RE.match(raw_line)
        if start_m:
            yaml_indent = len(start_m.group("ind"))
            continue

        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("Bail out!"):
            raise SimError(f"TAP stream bailed out on line {line_no}: {stripped}")

        plan_m = _TAP_PLAN_RE.match(raw_line)
        if plan_m:
            ind = len(plan_m.group("ind"))
            cnt = int(plan_m.group("count"))
            if ind == 0:
                if top_planned is not None:
                    raise SimError(f"duplicate top-level TAP plan on line {line_no}")
                top_planned = cnt
            else:
                if not stack or stack[-1]["indent"] >= ind:
                    raise SimError(f"unexpected indented TAP plan on line {line_no}")
                if stack[-1]["planned_children"] is not None:
                    raise SimError(f"duplicate subtest TAP plan on line {line_no}")
                stack[-1]["planned_children"] = cnt
            continue

        sub_m = _TAP_SUBTEST_RE.match(raw_line)
        if sub_m:
            ind = len(sub_m.group("ind"))
            name = sub_m.group("name").strip()
            if stack and stack[-1]["indent"] >= ind:
                raise SimError(
                    f"incomplete TAP stream: unclosed # Subtest {stack[-1]['name']!r} before line {line_no}"
                )
            stack.append({
                "indent": ind,
                "name": name,
                "observed_children": 0,
                "planned_children": None,
                "had_failed_child": False,
            })
            continue

        test_m = _TAP_TEST_RE.match(raw_line)
        if not test_m:
            continue

        ind = len(test_m.group("ind"))
        ok_flag = test_m.group("ok") == "ok"
        rest = test_m.group("rest").strip()
        dir_m = _TAP_DIRECTIVE_RE.match(rest)
        if dir_m:
            desc = dir_m.group("desc").strip()
            status = SKIP
        else:
            desc = rest
            status = PASS if ok_flag else FAIL

        if not desc:
            raise SimError(f"TAP test line {line_no} is missing a test name")

        if stack and stack[-1]["indent"] > ind:
            raise SimError(
                f"incomplete TAP stream: unclosed nested # Subtest {stack[-1]['name']!r} before line {line_no}"
            )

        had_failed_child = False
        if stack and stack[-1]["indent"] == ind:
            frame = stack.pop()
            obs = frame["observed_children"]
            pln = frame["planned_children"]
            if pln is not None and obs != pln:
                raise SimError(
                    f"incomplete TAP subtest {frame['name']!r}: plan expected {pln} test(s) but observed {obs}"
                )
            if obs > 0 and pln is None:
                raise SimError(f"incomplete TAP subtest {frame['name']!r}: missing subtest plan (1..N)")
            had_failed_child = frame["had_failed_child"]

        if had_failed_child and status == PASS:
            raise SimError(
                f"inconsistent TAP stream on line {line_no}: parent test {desc!r} reported ok despite a failed child subtest"
            )

        if stack:
            if ind <= stack[-1]["indent"]:
                raise SimError(f"malformed TAP indentation on line {line_no}")
            stack[-1]["observed_children"] += 1
            if status == FAIL or had_failed_child:
                stack[-1]["had_failed_child"] = True
        else:
            if ind != 0:
                raise SimError(f"indented TAP test line {line_no} outside any # Subtest")
            top_observed += 1

        # Always emit every test node (both leaf subtests and parent groups) so parent-level
        # failures (e.g. teardown/afterEach errors after passing children) stay comparable with
        # healthy passing baselines.
        full_name = " :: ".join([frame["name"] for frame in stack] + [desc]) if stack else desc
        if full_name in cases:
            raise SimError(f"duplicate case name {full_name!r} on TAP line {line_no}")
        cases[full_name] = status

    if yaml_indent is not None:
        raise SimError("incomplete TAP stream: unclosed YAML diagnostic block")
    if stack:
        raise SimError(f"incomplete TAP stream: unclosed # Subtest {stack[-1]['name']!r}")
    if top_planned is None:
        raise SimError("incomplete TAP stream: missing top-level plan (1..N)")
    if top_observed != top_planned:
        raise SimError(f"incomplete TAP stream: plan expected {top_planned} top-level test(s) but observed {top_observed}")
    if not cases:
        raise SimError("node-test TAP input contains no test results")
    return cases, {}


def convert_file(
    *,
    fmt: str,
    input_path: Path,
    output_path: Path,
    evaluator_id: str,
    benchmark_id: str,
    candidate_ref: str = "",
    measured_at: str = "",
    uncommitted_edits: bool = False,
    instrument: Mapping[str, str] | None = None,
    labels: Mapping[str, str] | None = None,
    metrics: Mapping[str, float] | None = None,
    rows_key: str | None = None,
    case_field: str = "case",
    status_field: str | None = None,
    passed_field: str | None = None,
    score_field: str | None = None,
    threshold: float | None = None,
    direction: str = "gte",
    detail_field: str | None = None,
) -> dict[str, Any]:
    """Convert an exported eval file into a validated ``sim.eval_result.v2`` file at ``output_path``."""

    if fmt not in ("case-map", "rows", "csv", "go-test", "node-test"):
        raise SimError(f"unsupported format {fmt!r}; choose 'case-map', 'rows', 'csv', 'go-test' or 'node-test'")
    if direction not in ("gte", "lte"):
        raise SimError("--direction must be 'gte' or 'lte'")

    if fmt in ("rows", "csv"):
        modes = [m for m in (status_field, passed_field, score_field) if m is not None]
        if len(modes) != 1:
            raise SimError("specify exactly one of --status-field, --passed-field or --score-field")
        if score_field is not None:
            if threshold is None or type(threshold) is bool or not math.isfinite(float(threshold)):
                raise SimError("--score-field requires a finite numeric --threshold")
        elif threshold is not None:
            raise SimError("--threshold is only valid with --score-field")
    else:
        if any(x is not None for x in (rows_key, status_field, passed_field, score_field, threshold, detail_field)):
            raise SimError("row/CSV field mapping flags are only valid with 'rows' or 'csv' format")

    in_abs = input_path if input_path.is_absolute() else (Path.cwd() / input_path)
    out_abs = output_path if output_path.is_absolute() else (Path.cwd() / output_path)
    if not in_abs.name or in_abs.name in (".", ".."):
        raise SimError(f"--input {input_path} is not a valid file path")
    if not out_abs.name or out_abs.name in (".", ".."):
        raise SimError(f"--output {output_path} is not a valid file path")

    try:
        in_parent_fd = _open_dir_chain(in_abs.parent)
    except FileNotFoundError as exc:
        raise SimError(f"input parent directory {input_path.parent} does not exist") from exc
    try:
        try:
            in_fd = os.open(in_abs.name, _NOFOLLOW_READ, dir_fd=in_parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SimError(f"--input {input_path} is a symbolic link; refusing to read symlink") from exc
            raise SimError(f"cannot open --input {input_path}: {exc}") from exc
        with os.fdopen(in_fd, "rb") as handle:
            in_st = os.fstat(handle.fileno())
            if not stat.S_ISREG(in_st.st_mode):
                raise SimError(f"--input {input_path} is not a regular file")
            raw_bytes = handle.read(MAX_INPUT_BYTES + 1)
    finally:
        os.close(in_parent_fd)

    if len(raw_bytes) > MAX_INPUT_BYTES:
        raise SimError(f"input file exceeds {MAX_INPUT_BYTES} bytes")
    source_sha = hashlib.sha256(raw_bytes).hexdigest()
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SimError(f"{input_path.name} is not valid UTF-8: {exc}") from exc

    if fmt == "case-map":
        cases, detail = _parse_case_map(raw_text)
    elif fmt == "go-test":
        cases, detail = _parse_go_test(raw_text)
    elif fmt == "node-test":
        cases, detail = _parse_node_test_tap(raw_text)
    elif fmt == "rows":
        cases, detail = _parse_rows(
            raw_text,
            rows_key=rows_key,
            case_field=case_field,
            status_field=status_field,
            passed_field=passed_field,
            score_field=score_field,
            threshold=threshold,
            direction=direction,
            detail_field=detail_field,
        )
    else:
        cases, detail = _parse_csv(
            raw_text,
            case_field=case_field,
            status_field=status_field,
            passed_field=passed_field,
            score_field=score_field,
            threshold=threshold,
            direction=direction,
            detail_field=detail_field,
        )

    inst = dict(instrument or {})
    lbls = dict(labels or {})
    stated = {"benchmark", *inst.keys(), *lbls.keys()}
    if candidate_ref:
        stated.add("revision")

    doc: dict[str, Any] = {
        "schema": EVAL_SCHEMA,
        "evaluator_id": evaluator_id,
        "benchmark_id": benchmark_id,
        "cases": cases,
        "source_sha256": source_sha,
        "stated_by_author": sorted(stated),
    }
    if inst:
        doc["instrument"] = inst
    if lbls:
        doc["labels"] = lbls
    if candidate_ref:
        doc["candidate_ref"] = candidate_ref
    if uncommitted_edits:
        doc["uncommitted_edits"] = True
    if measured_at:
        doc["measured_at"] = measured_at
    if detail:
        doc["detail"] = detail
    if metrics:
        doc["metrics"] = dict(metrics)

    rendered = (json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")

    # Retain output parent via dir_fd + O_NOFOLLOW; stage inside a private 0o700 sibling dir on the same filesystem,
    # validate exact bytes from the open descriptor, then atomically replace via stage_fd -> out_parent_fd.
    try:
        out_parent_fd = _open_dir_chain(out_abs.parent)
    except FileNotFoundError as exc:
        raise SimError(f"output parent directory {output_path.parent} does not exist") from exc

    stage_name = f".wisemem-stage-{uuid.uuid4().hex[:12]}"
    staged_file = "output.json"
    stage_fd: int | None = None
    created_stage_dir = False
    created_staged_file = False
    try:
        file_mode = 0o644
        try:
            out_st = os.lstat(out_abs.name, dir_fd=out_parent_fd)
        except FileNotFoundError:
            out_st = None
        if out_st is not None:
            if stat.S_ISLNK(out_st.st_mode):
                raise SimError(f"--output {output_path} is a symbolic link; refusing to overwrite")
            if not stat.S_ISREG(out_st.st_mode):
                raise SimError(f"--output {output_path} is not a regular file")
            if (out_st.st_dev, out_st.st_ino) == (in_st.st_dev, in_st.st_ino):
                raise SimError("--input and --output must not refer to the same file")
            file_mode = stat.S_IMODE(out_st.st_mode)

        os.mkdir(stage_name, 0o700, dir_fd=out_parent_fd)
        created_stage_dir = True
        stage_fd = os.open(
            stage_name,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=out_parent_fd,
        )
        stage_st = os.fstat(stage_fd)
        if stage_st.st_uid != os.geteuid() or (stat.S_IMODE(stage_st.st_mode) & 0o077) != 0:
            raise SimError("private staging directory permissions check failed")

        tmp_fd = os.open(staged_file, _NOFOLLOW_TMP, 0o600, dir_fd=stage_fd)
        created_staged_file = True
        with os.fdopen(tmp_fd, "w+b") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
            handle.seek(0)
            written_bytes = handle.read()
            tmp_st = os.fstat(handle.fileno())
            _parse_eval_document_bytes(written_bytes, name=out_abs.name, file_mtime=tmp_st.st_mtime)
            os.fchmod(handle.fileno(), file_mode)
        os.replace(staged_file, out_abs.name, src_dir_fd=stage_fd, dst_dir_fd=out_parent_fd)
        created_staged_file = False
    finally:
        if stage_fd is not None:
            if created_staged_file:
                try:
                    os.unlink(staged_file, dir_fd=stage_fd)
                except OSError:
                    pass
            os.close(stage_fd)
        if created_stage_dir:
            try:
                os.rmdir(stage_name, dir_fd=out_parent_fd)
            except OSError:
                pass
        os.close(out_parent_fd)

    return {
        "output": str(output_path),
        "schema": EVAL_SCHEMA,
        "cases_count": len(cases),
        "source_sha256": source_sha,
        "source_mtime": in_st.st_mtime,
        "source_atime": in_st.st_atime,
        "measured_at_supplied": bool(measured_at),
        "timing_note": (
            "measured_at was recorded in the document."
            if measured_at
            else "measured_at was omitted; wisemem will fall back to the converted file's mtime (conversion time, not original run time)."
        ),
    }


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="wisemem-convert",
        description="Convert exported eval or test runner files (case-map JSON, rows JSON/JSONL, CSV, go-test JSON, node-test TAP) into validated sim.eval_result.v2 documents.",
    )
    root.add_argument("--version", action="version", version=f"wisemem-convert {__version__}")
    root.add_argument("format", choices=("case-map", "rows", "csv", "go-test", "node-test"), help="input export format")
    root.add_argument("--input", required=True, type=Path, help="source export file")
    root.add_argument("--output", required=True, type=Path, help="destination sim.eval_result.v2 JSON file")
    root.add_argument("--evaluator-id", required=True, help="evaluator identifier (e.g. agnost, braintrust, langfuse, langsmith)")
    root.add_argument("--benchmark-id", required=True, help="benchmark/dataset identifier (marked as stated)")
    root.add_argument("--candidate-ref", default="", help="candidate revision identifier (maps to candidate_ref; marked 'revision' stated)")
    root.add_argument("--measured-at", default="", help="original run completion time in UTC (YYYY-MM-DDTHH:MM:SSZ)")
    root.add_argument("--uncommitted-edits", action="store_true", help="mark candidate tree as having uncommitted edits")
    root.add_argument("--instrument", action="append", default=[], metavar="KEY=VAL", help="instrument metadata entry (repeatable)")
    root.add_argument("--label", action="append", default=[], metavar="KEY=VAL", help="label metadata entry such as model=gpt-5 (repeatable)")
    root.add_argument("--metric", action="append", default=[], metavar="KEY=NUM", help="run metric such as cost_usd=0.42 or tokens=18500 (repeatable)")
    root.add_argument("--rows-key", default=None, help="rows format: field path to array when input is a JSON object")
    root.add_argument("--case-field", default="case", help="rows/csv: field name holding exact case name (default: case)")
    root.add_argument("--status-field", default=None, help="rows/csv: field holding exact 'pass'|'fail'|'skip'")
    root.add_argument("--passed-field", default=None, help="rows/csv: field holding boolean pass/fail")
    root.add_argument("--score-field", default=None, help="rows/csv: field holding finite numeric score (requires --threshold)")
    root.add_argument("--threshold", type=float, default=None, help="rows/csv with --score-field: finite numeric threshold")
    root.add_argument("--direction", choices=("gte", "lte"), default="gte", help="score pass direction: gte (>=) or lte (<=)")
    root.add_argument("--detail-field", default=None, help="rows/csv: optional field holding share string like '4/5'")
    return root


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        inst = _parse_kv_pairs(args.instrument, flag="--instrument")
        lbls = _parse_kv_pairs(args.label, flag="--label")
        mets = _parse_metric_pairs(args.metric)
        summary = convert_file(
            fmt=args.format,
            input_path=args.input,
            output_path=args.output,
            evaluator_id=args.evaluator_id,
            benchmark_id=args.benchmark_id,
            candidate_ref=args.candidate_ref,
            measured_at=args.measured_at,
            uncommitted_edits=args.uncommitted_edits,
            instrument=inst,
            labels=lbls,
            metrics=mets,
            rows_key=args.rows_key,
            case_field=args.case_field,
            status_field=args.status_field,
            passed_field=args.passed_field,
            score_field=args.score_field,
            threshold=args.threshold,
            direction=args.direction,
            detail_field=args.detail_field,
        )
        sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    except (SimError, OSError) as exc:
        print(f"wisemem-convert: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
