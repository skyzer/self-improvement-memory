"""The two inputs the log accepts: an evaluation JSON document and a JUnit XML report.

This is the attach contract.  Any test that can write one of these two files
per run can be logged; a project with its own results format converts it to
the JSON document (``sim.eval_result.v2``, described in the README).

Each reader takes the run with the change and the run without it, refuses the
pair when the two cannot be compared, and returns a *reading*: case statuses
before and after, what regressed and improved, the setting, and a hash and a
time for the results.  Nothing but names, statuses, hashes and short labels
leaves a results file.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ElementTree
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from .core import DEFAULT_RULE, PASS, SKIP, STATUSES, TIME_FORMAT, SimError, compare, public_name, public_text, utc

EVAL_SCHEMA = "sim.eval_result.v2"
EVAL_REQUIRED = {"schema", "evaluator_id", "benchmark_id", "cases"}
EVAL_OPTIONAL = {"instrument", "labels", "candidate_ref", "uncommitted_edits", "measured_at", "source_sha256",
                 "detail", "comparison", "stated_by_author"}
JUNIT = "junit"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_NOT_NAME = re.compile(r"[^A-Za-z0-9_.:/@#\[\]()=,+-]+")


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
        public_name(name, what=f"a case name in {where}")
        if status not in STATUSES:
            raise SimError(f"not comparable: {where} gives {name} the status {status!r}; it must be pass, fail or skip")
    return dict(cases)


def _labels(value: Any, *, what: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise SimError(f"{what} must be an object of short strings")
    return {public_name(key, what=f"a key of {what}"): public_text(text, what=f"{what}.{key}", limit=200) if text != "" else ""
            for key, text in sorted(value.items())}


def _eval_document(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    try:
        document = json.loads(raw)
    except ValueError as error:
        raise SimError(f"{path.name} is not JSON: {error}") from error
    if not isinstance(document, dict) or document.get("schema") != EVAL_SCHEMA:
        raise SimError(f"{path.name} is not a {EVAL_SCHEMA} document")
    missing, unknown = sorted(EVAL_REQUIRED - set(document)), sorted(set(document) - EVAL_REQUIRED - EVAL_OPTIONAL)
    if missing or unknown:
        raise SimError(f"{path.name} is not a {EVAL_SCHEMA} document: missing {missing or 'nothing'}, unknown {unknown or 'nothing'}")
    cases = _statuses(document["cases"], where=path.name)
    detail = document.get("detail", {})
    if not isinstance(detail, dict) or set(detail) - set(cases):
        raise SimError(f"{path.name}: detail must give a short text for cases the document lists")
    source, at = document.get("source_sha256", ""), document.get("measured_at", "")
    if source and not _SHA256.match(str(source)):
        raise SimError(f"{path.name}: source_sha256 must be a sha256 in lower-case hex")
    if at:
        try:
            datetime.strptime(str(at), TIME_FORMAT)
        except ValueError as error:
            raise SimError(f"{path.name}: measured_at must look like 2026-01-31T12:00:00Z") from error
    if not isinstance(document.get("uncommitted_edits", False), bool):
        raise SimError(f"{path.name}: uncommitted_edits must be true or false")
    return {
        "evaluator": public_name(document["evaluator_id"], what=f"evaluator_id in {path.name}"),
        "benchmark": public_name(document["benchmark_id"], what=f"benchmark_id in {path.name}"),
        "instrument": _labels(document.get("instrument", {}), what="instrument"),
        "labels": _labels(document.get("labels", {}), what="labels"),
        "revision": public_name(document["candidate_ref"], what=f"candidate_ref in {path.name}") if document.get("candidate_ref") else "",
        "uncommitted_edits": document.get("uncommitted_edits", False),
        "cases": cases,
        "detail": {name: public_text(text, what=f"detail of {name}", limit=40) for name, text in detail.items()},
        "comparison": document.get("comparison"),
        "stated_by_author": document.get("stated_by_author", []),
        "sha256": source or hashlib.sha256(raw).hexdigest(),
        "time": (at, "document") if at else (utc(path.stat().st_mtime), "file"),
    }


def _supplied(comparison: Any, before: Mapping[str, str], after: Mapping[str, str], *, where: str) -> tuple[str, list[str], list[str]]:
    """An evaluator's own verdict on what regressed and improved, checked against the statuses it came with."""

    if not isinstance(comparison, dict) or set(comparison) != {"rule", "regressed", "improved"}:
        raise SimError(f"{where}: comparison must hold exactly rule, regressed and improved")
    regressed, improved = comparison["regressed"], comparison["improved"]
    if not all(isinstance(names, list) and all(isinstance(name, str) and name in after for name in names) for names in (regressed, improved)):
        raise SimError(f"{where}: comparison names a case the document does not list")
    wrong = sorted(name for name in improved if after[name] != PASS or before[name] == PASS)
    if wrong or set(regressed) & set(improved):
        raise SimError(f"{where}: comparison calls {', '.join(wrong[:5]) or 'one case'} improved, "
                       "but improved means it did not pass in the baseline and passes now")
    return public_name(comparison["rule"], what="comparison.rule"), sorted(set(regressed)), sorted(set(improved))


def read_eval_json(results: Path, baseline: Path) -> dict[str, Any]:
    """Two ``sim.eval_result.v2`` documents as a reading, or a refusal."""

    after, before = _eval_document(results), _eval_document(baseline)
    if before["comparison"] is not None:
        raise SimError(f"{baseline.name}: a baseline carries no comparison; it belongs to the run with the change")
    for field in ("evaluator", "benchmark", "instrument"):
        if before[field] != after[field]:
            raise SimError(f"not comparable: {field} is {before[field]!r} in {baseline.name} and {after[field]!r} in {results.name}")
    _same_questions(before["cases"], after["cases"], results=results, baseline=baseline)
    stated = after["stated_by_author"]
    known = {"revision", "benchmark", *after["instrument"], *after["labels"]}
    if len(known) != 2 + len(after["instrument"]) + len(after["labels"]):
        raise SimError(f"{results.name}: instrument and labels must use different keys, and neither revision nor benchmark")
    if not isinstance(stated, list) or set(stated) - known:
        raise SimError(f"{results.name}: stated_by_author may name only {', '.join(sorted(known))}")
    if after["comparison"] is None:
        rule, (regressed, improved) = DEFAULT_RULE, compare(before["cases"], after["cases"])
    else:
        rule, regressed, improved = _supplied(after["comparison"], before["cases"], after["cases"], where=results.name)
    return {
        "before": before["cases"], "after": after["cases"],
        "detail": {"before": before["detail"], "after": after["detail"]},
        "regressed": regressed, "improved": improved,
        "results_sha256": after["sha256"], "baseline_sha256": before["sha256"],
        "results_time": after["time"][0], "results_time_from": after["time"][1],
        "setting": {
            "evaluator": after["evaluator"], "benchmark": after["benchmark"],
            "instrument": after["instrument"], "labels": after["labels"],
            "revision": after["revision"], "baseline_revision": before["revision"],
            "uncommitted_edits": [side for side, document in (("results", after), ("baseline", before)) if document["uncommitted_edits"]],
            "comparison_rule": rule, "stated_by_author": sorted(stated),
        },
    }


def _junit_cases(path: Path) -> tuple[dict[str, str], bytes]:
    raw = path.read_bytes()
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as error:
        raise SimError(f"{path.name} is not a JUnit XML report: {error}") from error
    cases: dict[str, str] = {}
    for case in root.iter("testcase"):
        classname, name = (case.get("classname") or "").strip(), (case.get("name") or "").strip()
        # A parametrised name can hold any text; what is outside the identifier alphabet becomes "_".
        identifier = _NOT_NAME.sub("_", f"{classname}::{name}" if classname else name)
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
    regressed, improved = compare(before, after)
    stated = {"benchmark": benchmark, "revision": revision, "baseline_revision": baseline_revision}
    return {
        "before": before, "after": after, "regressed": regressed, "improved": improved,
        "results_sha256": hashlib.sha256(after_raw).hexdigest(), "baseline_sha256": hashlib.sha256(before_raw).hexdigest(),
        "results_time": utc(results.stat().st_mtime), "results_time_from": "file",
        "setting": {
            "evaluator": JUNIT, "instrument": {}, "labels": {}, "uncommitted_edits": [], "comparison_rule": DEFAULT_RULE,
            **{key: public_name(value, what=f"--{key.replace('_', '-')}") if value else "" for key, value in stated.items()},
            "stated_by_author": sorted(key for key in ("benchmark", "revision") if stated[key]),
        },
    }
