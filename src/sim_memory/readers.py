"""The two inputs the log accepts: an evaluation JSON document and a JUnit XML report.

This is the attach contract.  Any test that can write one of these two files
per run can be logged; a project with its own results format converts it to
the JSON document (``sim.eval_result.v2``, described in the README).

Each reader takes the run with the change and the run without it, refuses the
pair when the two cannot be compared, and returns a *reading*: case statuses
before and after, what regressed, the setting, and a hash and a time for the
results.  Names, statuses, hashes, short labels and a share such as ``4/5``
are all that leave a results file, and every name is taken exactly as it is
written or refused.  A case name is any one line of printable text; ids and
keys are plain identifiers.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import xml.etree.ElementTree as ElementTree
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from .core import (
    DEFAULT_RULE,
    MAX_METRICS,
    MAX_METRIC_VALUE,
    PASS,
    SKIP,
    STATUSES,
    TIME_FORMAT,
    SimError,
    case_name,
    default_regressed,
    identifier,
    short_text,
    utc,
)

EVAL_SCHEMA = "sim.eval_result.v2"
EVAL_REQUIRED = {"schema", "evaluator_id", "benchmark_id", "cases"}
EVAL_OPTIONAL = {"instrument", "labels", "candidate_ref", "uncommitted_edits", "measured_at", "source_sha256",
                 "detail", "comparison", "stated_by_author", "metrics"}
JUNIT = "junit"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SHARE = re.compile(r"\d{1,9}/\d{1,9}")


def _same_questions(before: Mapping[str, str], after: Mapping[str, str], *, results: Path, baseline: Path) -> None:
    """Refuse two runs that did not ask the same cases, or where one measured nothing."""

    for path, statuses in ((baseline, before), (results, after)):
        if all(status == SKIP for status in statuses.values()):
            raise SimError(f"not comparable: every case in {path.name} is a skip, so that run measured nothing")
    different = sorted(set(before) ^ set(after))
    if different:
        raise SimError(f"not comparable: {baseline.name} has {len(before)} case(s) and {results.name} has {len(after)}; "
                       f"the two runs must ask the same cases (differs: {', '.join(different[:5])})")


def _statuses(cases: Any, *, where: str) -> dict[str, str]:
    if not isinstance(cases, dict) or not cases:
        raise SimError(f"{where} has no cases")
    for name, status in cases.items():
        case_name(name, what=f"a case name in {where}")
        if type(status) is not str or status not in STATUSES:
            raise SimError(f"not comparable: {where} gives {name} the status {status!r}; it must be pass, fail or skip")
    return dict(cases)


def _labels(value: Any, *, what: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise SimError(f"{what} must be an object of short strings")
    for key, text in value.items():
        identifier(key, what=f"a key of {what}")
        if type(text) is not str or (text and short_text(text, what=f"{what}.{key}", limit=200) != text):
            raise SimError(f"{what}.{key} must be a short string without leading, trailing or repeated white space")
    return dict(sorted(value.items()))


def _metrics(value: Any, *, where: str) -> dict[str, float]:
    if not isinstance(value, dict) or len(value) > MAX_METRICS:
        raise SimError(f"{where}: metrics must be an object of at most {MAX_METRICS} finite non-negative numbers")
    out: dict[str, float] = {}
    for key, num in value.items():
        identifier(key, what=f"a key of metrics in {where}")
        if type(num) not in (int, float):
            raise SimError(f"{where}: metrics.{key} must be a finite non-negative number (not bool/string)")
        try:
            fval = float(num)
        except OverflowError as exc:
            raise SimError(f"{where}: metrics.{key} exceeds maximum supported magnitude ({MAX_METRIC_VALUE:g})") from exc
        if not math.isfinite(fval) or fval < 0 or fval > MAX_METRIC_VALUE:
            raise SimError(f"{where}: metrics.{key} must be a finite number in 0..{MAX_METRIC_VALUE:g}")
        out[key] = fval if isinstance(num, float) else num
    return dict(sorted(out.items()))


def _parse_eval_document_bytes(raw: bytes, *, name: str, file_mtime: float | None) -> dict[str, Any]:
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise SimError(f"{name} is not JSON: {error}") from error
    if not isinstance(document, dict) or document.get("schema") != EVAL_SCHEMA:
        raise SimError(f"{name} is not a {EVAL_SCHEMA} document")
    missing, unknown = sorted(EVAL_REQUIRED - set(document)), sorted(set(document) - EVAL_REQUIRED - EVAL_OPTIONAL)
    if missing or unknown:
        raise SimError(f"{name} is not a {EVAL_SCHEMA} document: missing {missing or 'nothing'}, unknown {unknown or 'nothing'}")
    cases = _statuses(document["cases"], where=name)
    detail = document.get("detail", {})
    if (not isinstance(detail, dict) or set(detail) - set(cases)
            or not all(type(share) is str and _SHARE.fullmatch(share) for share in detail.values())):
        raise SimError(f"{name}: detail gives a share such as 4/5 (digits/digits) to cases the document lists, and nothing else")
    source, at = document.get("source_sha256", ""), document.get("measured_at", "")
    if source != "" and not (type(source) is str and _SHA256.fullmatch(source)):
        raise SimError(f"{name}: source_sha256 must be a sha256 in lower-case hex")
    if at != "":
        if type(at) is not str:
            raise SimError(f"{name}: measured_at must look like 2026-01-31T12:00:00Z")
        try:
            at = datetime.strptime(at, TIME_FORMAT).strftime(TIME_FORMAT)  # stored as parsed, so two times compare as text
        except (TypeError, ValueError) as error:
            raise SimError(f"{name}: measured_at must look like 2026-01-31T12:00:00Z") from error
    if type(document.get("uncommitted_edits", False)) is not bool:
        raise SimError(f"{name}: uncommitted_edits must be true or false")
    instrument, labels = _labels(document.get("instrument", {}), what="instrument"), _labels(document.get("labels", {}), what="labels")
    metrics = _metrics(document.get("metrics", {}), where=name) if "metrics" in document else {}
    known = {"revision", "benchmark", *instrument, *labels}
    if len(known) != 2 + len(instrument) + len(labels):
        raise SimError(f"{name}: instrument and labels must use different keys, and neither revision nor benchmark")
    stated = document.get("stated_by_author", [])
    if not isinstance(stated, list) or not all(type(entry) is str and entry in known for entry in stated):
        raise SimError(f"{name}: stated_by_author may name only {', '.join(sorted(known))}")
    if at:
        time_pair = (at, "document")
    elif file_mtime is not None:
        time_pair = (utc(file_mtime), "file")
    else:
        raise SimError(f"{name}: measured_at is required when no file modification time is available")
    return {
        "evaluator": identifier(document["evaluator_id"], what=f"evaluator_id in {name}"),
        "benchmark": identifier(document["benchmark_id"], what=f"benchmark_id in {name}"),
        "instrument": instrument,
        "labels": labels,
        "revision": identifier(document["candidate_ref"], what=f"candidate_ref in {name}") if document.get("candidate_ref", "") != "" else "",
        "uncommitted_edits": document.get("uncommitted_edits", False),
        "cases": cases,
        "detail": dict(detail),
        "metrics": metrics,
        "comparison": document.get("comparison"),
        "stated_by_author": set(stated),
        "sha256": source or hashlib.sha256(raw).hexdigest(),
        "time": time_pair,
    }


def _eval_document(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    return _parse_eval_document_bytes(raw, name=path.name, file_mtime=path.stat().st_mtime)


def _supplied(comparison: Any, before: Mapping[str, str], after: Mapping[str, str], *, where: str) -> tuple[str, list[str]]:
    """An evaluator's own verdict on what regressed, checked against the statuses it came with."""

    if not isinstance(comparison, dict) or set(comparison) != {"rule", "regressed"}:
        raise SimError(f"{where}: comparison must hold exactly rule and regressed")
    regressed = comparison["regressed"]
    if not isinstance(regressed, list) or not all(isinstance(name, str) and name in after for name in regressed):
        raise SimError(f"{where}: comparison names a case the document does not list")
    wrong = sorted(name for name in regressed if before[name] != PASS and after[name] == PASS)
    if wrong:
        raise SimError(f"{where}: comparison calls {', '.join(wrong[:5])} regressed, but it did not pass in the baseline and passes now")
    rule = identifier(comparison["rule"], what="comparison.rule")
    if rule == DEFAULT_RULE:
        raise SimError(f"{where}: comparison.rule {DEFAULT_RULE!r} is reserved for the log's built-in comparison rule")
    return rule, sorted(set(regressed))


def read_eval_json(results: Path, baseline: Path) -> dict[str, Any]:
    """Two ``sim.eval_result.v2`` documents as a reading, or a refusal."""

    after, before = _eval_document(results), _eval_document(baseline)
    if before["comparison"] is not None:
        raise SimError(f"{baseline.name}: a baseline carries no comparison; it belongs to the run with the change")
    for field in ("evaluator", "benchmark", "instrument"):
        if before[field] != after[field]:
            raise SimError(f"not comparable: {field} is {before[field]!r} in {baseline.name} and {after[field]!r} in {results.name}")
    _same_questions(before["cases"], after["cases"], results=results, baseline=baseline)
    if after["comparison"] is None:
        rule, regressed = DEFAULT_RULE, default_regressed(before["cases"], after["cases"])
    else:
        rule, regressed = _supplied(after["comparison"], before["cases"], after["cases"], where=results.name)
    common_metrics = {
        key: {"before": before["metrics"][key], "after": after["metrics"][key]}
        for key in sorted(set(before["metrics"]) & set(after["metrics"]))
    }
    reading: dict[str, Any] = {
        "before": before["cases"], "after": after["cases"],
        "detail": {"before": before["detail"], "after": after["detail"]},
        "regressed": regressed,
        "results_sha256": after["sha256"], "baseline_sha256": before["sha256"],
        "results_time": after["time"][0], "results_time_from": after["time"][1],
        "setting": {
            "evaluator": after["evaluator"], "benchmark": after["benchmark"],
            "instrument": after["instrument"], "labels": after["labels"],
            "revision": after["revision"], "baseline_revision": before["revision"],
            "uncommitted_edits": [side for side, document in (("results", after), ("baseline", before)) if document["uncommitted_edits"]],
            "comparison_rule": rule,
            # The baseline document's own statement matters for one thing: its revision.
            "stated_by_author": sorted(after["stated_by_author"] | ({"baseline_revision"} if "revision" in before["stated_by_author"] else set())),
        },
    }
    if common_metrics:
        reading["metrics"] = common_metrics
    return reading


def _junit_cases(path: Path) -> tuple[dict[str, str], bytes]:
    raw = path.read_bytes()
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as error:
        raise SimError(f"{path.name} is not a JUnit XML report: {error}") from error
    cases: dict[str, str] = {}
    for case in root.iter("testcase"):
        classname, name = case.get("classname") or "", case.get("name") or ""
        identifier = f"{classname}::{name}" if classname else name  # as the report writes them; nothing is replaced
        if identifier in cases:
            raise SimError(f"not comparable: {path.name} lists {identifier} twice")
        failed = case.find("failure") is not None or case.find("error") is not None
        cases[identifier] = "fail" if failed else "skip" if case.find("skipped") is not None else "pass"
    return _statuses(cases, where=path.name), raw


def read_junit(results: Path, baseline: Path, *, benchmark: str = "", revision: str = "", baseline_revision: str = "") -> dict[str, Any]:
    """Two JUnit XML reports as a reading, or a refusal.

    Only test names and statuses are read; failure messages and tracebacks
    stay in the report.  A report does not say what it measured, so the
    benchmark name and the two revisions are the author's statement.
    """

    (after, after_raw), (before, before_raw) = _junit_cases(results), _junit_cases(baseline)
    _same_questions(before, after, results=results, baseline=baseline)
    stated = {"benchmark": benchmark, "revision": revision, "baseline_revision": baseline_revision}
    return {
        "before": before, "after": after, "regressed": default_regressed(before, after),
        "results_sha256": hashlib.sha256(after_raw).hexdigest(), "baseline_sha256": hashlib.sha256(before_raw).hexdigest(),
        "results_time": utc(results.stat().st_mtime), "results_time_from": "file",
        "setting": {
            "evaluator": JUNIT, "instrument": {}, "labels": {}, "uncommitted_edits": [], "comparison_rule": DEFAULT_RULE,
            **{key: identifier(value, what=f"--{key.replace('_', '-')}") if value else "" for key, value in stated.items()},
            "stated_by_author": sorted(key for key in stated if stated[key]),
        },
    }
