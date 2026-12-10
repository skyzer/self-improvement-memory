"""Read-only queries, policy checks and audits over an experiment-log store.

Nothing in this module writes to disk.  Every query reads the store through
``core.load_attempts`` (refusing malformed or symlinked store entries), preserves
exact case names without trimming, keeps ``measured`` separate from ``decided``,
and returns a closed, versioned JSON-serialisable dictionary:

* ``sim.why.v1``   -- targeted lookup by file, case or problem (``why``)
* ``sim.check.v1`` -- read-only attempt check and policy gates (``check_attempt``)
* ``sim.audit.v1`` -- explicit-reference setting drift and store health (``audit``)
* ``sim.tldr.v1``  -- laconic before/after percentage & metric delta summary (``tldr``)
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from .core import (
    DEFAULT_RULE,
    FAIL,
    NAME_RE,
    PASS,
    PROBLEM_RE,
    SKIP,
    SimError,
    _move_base_status,
    case_name,
    identifier,
    load_attempts,
    repository_path,
    score,
)

WHY_SCHEMA = "sim.why.v1"
CHECK_SCHEMA = "sim.check.v1"
AUDIT_SCHEMA = "sim.audit.v1"
TLDR_SCHEMA = "sim.tldr.v1"

CHECK_GATES = ("kept_without_fix", "late_prediction", "missed", "regression", "unmeasured")
MAX_MD_CASES = 50
MAX_MD_CHARS = 65536

_MD_SPECIAL = re.compile(r"([\\`*_~|[\]()<>#!&@])")
_HTML_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "@": "&#64;"}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


# -- shared helpers -----------------------------------------------------------


def _short(value: Any) -> str:
    text = str(value or "")
    return (text[:12] if re.fullmatch(r"[0-9a-f]{40,64}", text) else text) or "-"


def _text_name(name: str) -> str:
    return name if NAME_RE.fullmatch(name) else json.dumps(name, ensure_ascii=False)


def _text_moves(rows: Sequence[Any]) -> str:
    return ", ".join(
        _text_name(row) if isinstance(row, str) else f"{_text_name(row['id'])} ({row['was']} -> {row['now']})"
        for row in rows
    )


def _sanitize_single_line(text: str) -> str:
    """Force untrusted strings onto one printable line so Markdown code spans and list items cannot split."""

    return _CONTROL_RE.sub(" ", text)


def _md_escape(text: str) -> str:
    """Escape arbitrary prose for Markdown so HTML, links, tables, newlines and @mentions cannot trigger."""

    clean = _sanitize_single_line(text)

    def replace(match: re.Match[str]) -> str:
        ch = match.group(1)
        if ch in _HTML_ENTITIES:
            return _HTML_ENTITIES[ch]
        return "\\" + ch

    return _MD_SPECIAL.sub(replace, clean)


def _md_code(value: str) -> str:
    """Wrap an exact identifier, path or case name in a single-line GFM-safe inline code span."""

    clean = _sanitize_single_line(value)
    runs = [len(m.group(0)) for m in re.finditer(r"`+", clean)]
    fence = "`" * (max(runs, default=0) + 1)
    pad = " " if (clean.startswith(("`", " ")) or clean.endswith(("`", " "))) else ""
    return f"{fence}{pad}{clean}{pad}{fence}"


def _bound_markdown(text: str, *, limit: int = MAX_MD_CHARS) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n\n_(output truncated to stay within Markdown size limit)_\n"
    budget = max(0, limit - len(suffix))
    kept_lines: list[str] = []
    used = 0
    for line in text.splitlines():
        needed = len(line) + (1 if kept_lines else 0)
        if used + needed > budget:
            break
        kept_lines.append(line)
        used += needed
    return ("\n".join(kept_lines).rstrip() + suffix) if kept_lines else suffix.lstrip()


def _measured_cases(measured: Mapping[str, Any] | None) -> set[str]:
    if measured is None:
        return set()
    names = set(measured["already_passing"])
    for key in ("fixed", "missed", "regressed", "also_improved"):
        for row in measured[key]:
            names.add(row["id"])
    return names


def _attempt_cases(attempt: Mapping[str, Any], measured: Mapping[str, Any] | None = None) -> set[str]:
    effective = attempt["measured"] if measured is None else measured
    return set(attempt["predicted"]) | _measured_cases(effective)


def _attempt_flags(measured: Mapping[str, Any] | None, decided: Mapping[str, Any] | None) -> dict[str, bool | None]:
    if measured is None:
        return {
            "kept_without_fix": None,
            "has_regressions": None,
            "prediction_written_after_results": None,
            "uncommitted_edits": None,
        }
    kept_without_fix: bool | None = (bool(decided["kept"]) and not measured["fixed"]) if decided is not None else None
    return {
        "kept_without_fix": kept_without_fix,
        "has_regressions": bool(measured["regressed"]),
        "prediction_written_after_results": bool(measured["prediction_written_after_results"]),
        "uncommitted_edits": bool(measured["setting"]["uncommitted_edits"]),
    }


def _namespace_diff(actual: Mapping[str, str], reference: Mapping[str, str]) -> dict[str, dict[str, str | None]]:
    diff: dict[str, dict[str, str | None]] = {}
    for key in sorted(set(actual) | set(reference)):
        if actual.get(key) != reference.get(key):
            diff[key] = {"actual": actual.get(key), "reference": reference.get(key)}
    return diff


def _setting_diff(actual: Mapping[str, Any], reference: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Compare two settings across separate namespaces without flattening instrument and labels."""

    diff = {
        "evaluator": (
            {"actual": actual["evaluator"], "reference": reference["evaluator"]}
            if actual["evaluator"] != reference["evaluator"]
            else None
        ),
        "benchmark": (
            {"actual": actual["benchmark"], "reference": reference["benchmark"]}
            if actual["benchmark"] != reference["benchmark"]
            else None
        ),
        "instrument": _namespace_diff(actual["instrument"], reference["instrument"]),
        "labels": _namespace_diff(actual["labels"], reference["labels"]),
    }
    changed = any((diff["evaluator"] is not None, diff["benchmark"] is not None, bool(diff["instrument"]), bool(diff["labels"])))
    return changed, diff


def _format_setting_text(setting: Mapping[str, Any]) -> str:
    stated = set(setting["stated_by_author"])
    parts = [setting["evaluator"]]
    parts.append(f"benchmark {_short(setting['benchmark'])}" + (" (stated)" if "benchmark" in stated else ""))
    for key in sorted(setting["instrument"]):
        parts.append(f"instrument.{key} {_short(setting['instrument'][key])}" + (" (stated)" if key in stated else ""))
    for key in sorted(setting["labels"]):
        parts.append(f"label.{key} {_short(setting['labels'][key])}" + (" (stated)" if key in stated else ""))
    parts.append(f"revision {_short(setting['revision'])}" + (" (stated)" if "revision" in stated else ""))
    if setting["baseline_revision"]:
        parts.append(
            f"against {_short(setting['baseline_revision'])}" + (" (stated)" if "baseline_revision" in stated else "")
        )
    return ", ".join(parts) + f"; compared by {setting['comparison_rule']}"


def _format_matched_on_text(matched: Mapping[str, Any]) -> str:
    parts = []
    if matched["problem"]:
        parts.append("problem")
    if matched["files"]:
        parts.append("files: " + ", ".join(matched["files"]))
    if matched["cases"]:
        parts.append("cases: " + ", ".join(_text_name(c) for c in matched["cases"]))
    return "; ".join(parts)


def _format_matched_on_md(matched: Mapping[str, Any]) -> str:
    parts = []
    if matched["problem"]:
        parts.append("problem")
    if matched["files"]:
        parts.append("files " + ", ".join(_md_code(f) for f in matched["files"]))
    if matched["cases"]:
        shown = [_md_code(c) for c in matched["cases"][:MAX_MD_CASES]]
        extra = len(matched["cases"]) - len(shown)
        parts.append("cases " + ", ".join(shown) + (f" (+{extra} more)" if extra else ""))
    return "; ".join(parts)


def _format_md_moves(rows: Sequence[Any]) -> str:
    shown = rows[:MAX_MD_CASES]
    items = [
        _md_code(row) if isinstance(row, str) else f"{_md_code(row['id'])} ({_md_escape(row['was'])} -&gt; {_md_escape(row['now'])})"
        for row in shown
    ]
    extra = len(rows) - len(shown)
    return ", ".join(items) + (f" _(+{extra} more)_" if extra else "")


# -- why: targeted lookup -----------------------------------------------------


def why(
    store: Path,
    *,
    files: Sequence[str] = (),
    cases: Sequence[str] = (),
    problem: str | None = None,
) -> dict[str, Any]:
    """Targeted read-only lookup of recorded attempts matching any supplied file, case or problem."""

    if problem is not None:
        if not isinstance(problem, str) or not PROBLEM_RE.fullmatch(problem):
            raise SimError("--problem is a short slug such as flaky-retry-on-timeout (a-z, 0-9, hyphens)")
    if not files and not cases and problem is None:
        raise SimError("give at least one of --file, --case or --problem; use view to print the whole log")
    norm_files = sorted({repository_path(path) for path in files})
    norm_cases = sorted({case_name(item, what="--case") for item in cases})
    file_set, case_set = set(norm_files), set(norm_cases)

    attempts = load_attempts(store)
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    unmeasured: list[dict[str, Any]] = []

    for attempt in attempts:
        matched_problem = bool(problem is not None and attempt["problem"] == problem)
        matched_files = sorted(set(attempt["files"]) & file_set)
        matched_cases = sorted(_attempt_cases(attempt) & case_set)
        if not (matched_problem or matched_files or matched_cases):
            continue
        item = {
            "id": attempt["id"],
            "problem": attempt["problem"],
            "what": attempt["what"],
            "files": list(attempt["files"]),
            "predicted": list(attempt["predicted"]),
            "predicted_at": attempt["predicted_at"],
            "matched_on": {"problem": matched_problem, "files": matched_files, "cases": matched_cases},
            "measured": attempt["measured"],
            "decided": attempt["decided"],
            "flags": _attempt_flags(attempt["measured"], attempt["decided"]),
        }
        if attempt["decided"] is None:
            unmeasured.append(item)
        elif attempt["decided"]["kept"]:
            kept.append(item)
        else:
            dropped.append(item)

    return {
        "schema": WHY_SCHEMA,
        "query": {"problem": problem, "files": norm_files, "cases": norm_cases},
        "total_attempts_in_store": len(attempts),
        "matched_count": len(kept) + len(dropped) + len(unmeasured),
        "kept": kept,
        "dropped": dropped,
        "unmeasured": unmeasured,
    }


def format_why_text(report: Mapping[str, Any]) -> str:
    query = report["query"]
    selectors = []
    if query["problem"]:
        selectors.append(f"problem={query['problem']}")
    if query["files"]:
        selectors.append("files=" + ", ".join(query["files"]))
    if query["cases"]:
        selectors.append("cases=" + ", ".join(_text_name(c) for c in query["cases"]))
    lines = [
        "# Why lookup",
        f"query (match any): {'; '.join(selectors)}",
        f"{report['matched_count']} matching attempt(s) out of {report['total_attempts_in_store']} in store "
        f"({len(report['kept'])} kept by author, {len(report['dropped'])} dropped by author, {len(report['unmeasured'])} unmeasured).",
        "Searches only this store. measured = computed from results against baseline; decided = stated by author.",
    ]
    if report["matched_count"] == 0:
        lines.append("(no matching attempts)")
        return "\n".join(lines) + "\n"

    sections = (
        ("Kept by author", report["kept"]),
        ("Dropped by author", report["dropped"]),
        ("Not measured", report["unmeasured"]),
    )
    for heading, items in sections:
        if not items:
            continue
        lines += ["", f"## {heading} ({len(items)})"]
        for item in items:
            lines.append(f"- {item['id']} [{item['problem']}]: {item['what']}")
            lines.append(f"    matched on: {_format_matched_on_text(item['matched_on'])}")
            if item["files"]:
                lines.append(f"    files: {', '.join(item['files'])}")
            lines.append(f"    predicted ({len(item['predicted'])}): {_text_moves(item['predicted'])}")
            measured = item["measured"]
            if measured is None:
                lines.append(f"    NOT MEASURED (prediction written {item['predicted_at']})")
                continue
            lines.append(
                f"    measured: {len(measured['fixed'])} of {len(item['predicted'])} predicted fixed, "
                f"{len(measured['missed'])} missed, {len(measured['already_passing'])} already passing, "
                f"{len(measured['regressed'])} regressed, {len(measured['also_improved'])} improved without being predicted"
            )
            for label in ("fixed", "missed", "already_passing", "regressed", "also_improved"):
                if measured[label]:
                    lines.append(f"      {label.replace('_', ' ')}: {_text_moves(measured[label])}")
            decided = item["decided"]
            doubts = [
                text
                for text, applies in (
                    ("nothing predicted was fixed", not measured["fixed"]),
                    (f"{len(measured['regressed'])} regressed", bool(measured["regressed"])),
                )
                if applies
            ]
            label_dec = (
                "KEPT by the author" + (f", although {' and '.join(doubts)}" if doubts else "")
                if decided["kept"]
                else "DROPPED by the author"
            )
            lines.append(f"    decided: {label_dec}" + (f" -- {decided['note']}" if decided["note"] else ""))
            lines.append(f"    setting: {_format_setting_text(measured['setting'])}")
            if measured["prediction_written_after_results"]:
                lines.append(
                    f"    PREDICTION WRITTEN AFTER THE RESULTS: results {measured['results_time']} "
                    f"(from the {measured['results_time_from']}), prediction {item['predicted_at']}"
                )
            if measured["setting"]["uncommitted_edits"]:
                lines.append(
                    f"    UNCOMMITTED EDITS in the tree behind the {' and the '.join(measured['setting']['uncommitted_edits'])} run"
                )
    return "\n".join(lines) + "\n"


def format_why_markdown(report: Mapping[str, Any]) -> str:
    query = report["query"]
    selectors = []
    if query["problem"]:
        selectors.append(f"problem {_md_code(query['problem'])}")
    if query["files"]:
        selectors.append("files " + ", ".join(_md_code(f) for f in query["files"]))
    if query["cases"]:
        selectors.append("cases " + ", ".join(_md_code(c) for c in query["cases"][:MAX_MD_CASES]))
    lines = [
        "## Wise Memory — Why Lookup",
        "",
        f"- **Query (match any):** {'; '.join(selectors)}",
        f"- **Matches:** {report['matched_count']} of {report['total_attempts_in_store']} attempt(s) in store "
        f"({len(report['kept'])} kept by author, {len(report['dropped'])} dropped by author, {len(report['unmeasured'])} unmeasured)",
        "- _Searches only this store. `measured` is computed from baseline vs. results; `decided` is stated by the author._",
    ]
    if report["matched_count"] == 0:
        lines += ["", "_No matching attempts in this store._"]
        return _bound_markdown("\n".join(lines) + "\n")

    for heading, items in (
        ("Kept by author", report["kept"]),
        ("Dropped by author", report["dropped"]),
        ("Not measured", report["unmeasured"]),
    ):
        if not items:
            continue
        lines += ["", f"### {heading} ({len(items)})", ""]
        for item in items:
            lines.append(f"- {_md_code(item['id'])} ({_md_code(item['problem'])}): {_md_escape(item['what'])}")
            lines.append(f"  - Matched on: {_format_matched_on_md(item['matched_on'])}")
            measured = item["measured"]
            if measured is None:
                lines.append(f"  - Status: not measured (prediction written {_md_code(item['predicted_at'])})")
                continue
            lines.append(
                f"  - Measured: {len(measured['fixed'])}/{len(item['predicted'])} predicted fixed, "
                f"{len(measured['missed'])} missed, {len(measured['already_passing'])} already passing, "
                f"{len(measured['regressed'])} regressed, {len(measured['also_improved'])} also improved"
            )
            for label in ("fixed", "missed", "regressed"):
                if measured[label]:
                    lines.append(f"  - {label.capitalize()}: {_format_md_moves(measured[label])}")
            decided = item["decided"]
            note = f" — {_md_escape(decided['note'])}" if decided["note"] else ""
            flags = item["flags"]
            warnings = []
            if flags["kept_without_fix"]:
                warnings.append("nothing predicted was fixed")
            if flags["has_regressions"]:
                warnings.append(f"{len(measured['regressed'])} regressed")
            if flags["prediction_written_after_results"]:
                warnings.append("prediction written after results")
            if flags["uncommitted_edits"]:
                warnings.append("uncommitted edits")
            warn_text = f" _({'; '.join(warnings)})_" if warnings else ""
            state = "Kept by author" if decided["kept"] else "Dropped by author"
            lines.append(f"  - Decision: {state}{warn_text}{note}")
    return _bound_markdown("\n".join(lines) + "\n")


# -- check: read-only attempt check & policy gates ----------------------------


def _live_measured(target: Mapping[str, Any], reading: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "at": None,
        "setting": reading["setting"],
        "results_sha256": reading["results_sha256"],
        "baseline_sha256": reading["baseline_sha256"],
        "results_time": reading["results_time"],
        "results_time_from": reading["results_time_from"],
        "prediction_written_after_results": reading["results_time"] < target["predicted_at"],
        **score(target["predicted"], reading),
    }


def check_attempt(
    store: Path,
    attempt_id: str,
    *,
    reading: Mapping[str, Any] | None = None,
    gates: Sequence[str] = (),
) -> dict[str, Any]:
    """Read-only check of a recorded, live-compared or unmeasured attempt against optional policy gates.

    Raises ``SimError`` (exit 2 on CLI) when the attempt is missing, the store is
    malformed, live inputs are supplied for an already-measured attempt, or any
    selected gate requires evidence that is unavailable for the attempt's state.
    """

    selected_gates = sorted(set(gates))
    unknown = sorted(set(selected_gates) - set(CHECK_GATES))
    if unknown:
        raise SimError(f"unknown gate(s): {', '.join(unknown)}")

    attempts = load_attempts(store)
    found = [attempt for attempt in attempts if attempt["id"] == attempt_id]
    if not found:
        raise SimError(f"no attempt {attempt_id} in {store}")
    target = found[0]

    if reading is not None:
        if target["measured"] is not None:
            raise SimError(
                f"{attempt_id} is already measured in {store}; omit --results and --baseline to check the recorded attempt"
            )
        evidence_state = "live"
        recorded_in_store = False
        measured: dict[str, Any] | None = _live_measured(target, reading)
        decided: dict[str, Any] | None = None
    elif target["measured"] is not None:
        evidence_state = "recorded"
        recorded_in_store = True
        measured = target["measured"]
        decided = target["decided"]
    else:
        evidence_state = "unmeasured"
        recorded_in_store = False
        measured = None
        decided = None

    # Validate gate applicability strictly: never silently pass a gate with missing evidence.
    for gate in selected_gates:
        if gate in ("regression", "missed", "late_prediction") and evidence_state == "unmeasured":
            raise SimError(
                f"--fail-on-{gate.replace('_', '-')} requires measurement evidence "
                f"(a recorded attempt or --results and --baseline), but {attempt_id} is unmeasured"
            )
        if gate == "kept_without_fix" and evidence_state != "recorded":
            raise SimError(
                f"--fail-on-kept-without-fix requires a recorded decision in the store, "
                f"but {attempt_id} is in {evidence_state} state"
            )

    gate_checks: list[dict[str, Any]] = []
    for gate in selected_gates:
        if gate == "unmeasured":
            ok = evidence_state != "unmeasured"
            reason = (
                f"comparison present ({evidence_state})"
                if ok
                else "attempt has neither a recorded measurement nor a live comparison"
            )
        elif gate == "regression":
            assert measured is not None
            count = len(measured["regressed"])
            ok = count == 0
            reason = "no regressions" if ok else f"{count} case(s) regressed"
        elif gate == "missed":
            assert measured is not None
            count = len(measured["missed"])
            ok = count == 0
            reason = "all predicted cases passed" if ok else f"{count} predicted case(s) missed"
        elif gate == "late_prediction":
            assert measured is not None
            ok = not measured["prediction_written_after_results"]
            reason = (
                f"prediction clock time ({target['predicted_at']}) is not after results time ({measured['results_time']})"
                if ok
                else f"prediction ({target['predicted_at']}) was written after results ({measured['results_time']}, from the {measured['results_time_from']})"
            )
        elif gate == "kept_without_fix":
            assert measured is not None and decided is not None
            ok = not (decided["kept"] and not measured["fixed"])
            reason = (
                "not kept without a predicted fix"
                if ok
                else "kept by author although 0 predicted cases were fixed"
            )
        else:  # pragma: no cover - guarded by unknown check above
            raise SimError(f"unknown gate: {gate}")
        gate_checks.append({"gate": gate, "passed": ok, "reason": reason})

    if measured is None:
        summary: dict[str, Any] = {
            "predicted": len(target["predicted"]),
            "fixed": None,
            "missed": None,
            "already_passing": None,
            "regressed": None,
            "also_improved": None,
            "counts": None,
        }
    else:
        summary = {
            "predicted": len(target["predicted"]),
            "fixed": len(measured["fixed"]),
            "missed": len(measured["missed"]),
            "already_passing": len(measured["already_passing"]),
            "regressed": len(measured["regressed"]),
            "also_improved": len(measured["also_improved"]),
            "counts": {status: measured["counts"][status] for status in (PASS, FAIL, SKIP)},
        }

    # Related attempts across the store (exact overlap, explicit chronology without breaking timestamp ties).
    target_time = target["predicted_at"]
    target_files = set(target["files"])
    target_cases = _attempt_cases(target, measured=measured)
    related: list[dict[str, Any]] = []
    for other in attempts:
        if other["id"] == target["id"]:
            continue
        m_problem = other["problem"] == target["problem"]
        m_files = sorted(set(other["files"]) & target_files)
        m_cases = sorted(_attempt_cases(other) & target_cases)
        if not (m_problem or m_files or m_cases):
            continue
        if other["predicted_at"] < target_time:
            chronology = "earlier"
        elif other["predicted_at"] > target_time:
            chronology = "later"
        else:
            chronology = "same_timestamp"
        decision = None if other["decided"] is None else ("kept" if other["decided"]["kept"] else "dropped")
        related.append({
            "id": other["id"],
            "problem": other["problem"],
            "what": other["what"],
            "predicted_at": other["predicted_at"],
            "chronology": chronology,
            "decision": decision,
            "note": other["decided"]["note"] if other["decided"] is not None else "",
            "matched_on": {"problem": m_problem, "files": m_files, "cases": m_cases},
            "flags": _attempt_flags(other["measured"], other["decided"]),
        })

    return {
        "schema": CHECK_SCHEMA,
        "attempt": {
            "id": target["id"],
            "problem": target["problem"],
            "what": target["what"],
            "files": list(target["files"]),
            "predicted": list(target["predicted"]),
            "predicted_at": target["predicted_at"],
        },
        "evidence_state": evidence_state,
        "recorded_in_store": recorded_in_store,
        "summary": summary,
        "measured": measured,
        "decided": decided,
        "flags": _attempt_flags(measured, decided),
        "gates": {"passed": all(item["passed"] for item in gate_checks), "checks": gate_checks},
        "related_attempts": related,
    }


def format_check_text(report: Mapping[str, Any]) -> str:
    attempt = report["attempt"]
    state = report["evidence_state"]
    lines = [
        f"# Attempt check: {attempt['id']}",
        f"problem: {attempt['problem']}",
        f"what: {attempt['what']}",
    ]
    if attempt["files"]:
        lines.append(f"files: {', '.join(attempt['files'])}")
    lines.append(f"predicted ({len(attempt['predicted'])}): {_text_moves(attempt['predicted'])}")
    lines.append(
        f"evidence state: {state}"
        + (" (read-only comparison; attempt remains unmeasured in store)" if state == "live" else "")
    )

    measured = report["measured"]
    if measured is None:
        lines.append(f"NOT MEASURED (prediction written {attempt['predicted_at']})")
    else:
        summary = report["summary"]
        lines.append(
            f"measured: {summary['fixed']} of {summary['predicted']} predicted fixed, "
            f"{summary['missed']} missed, {summary['already_passing']} already passing, "
            f"{summary['regressed']} regressed, {summary['also_improved']} improved without being predicted"
        )
        for label in ("fixed", "missed", "already_passing", "regressed", "also_improved"):
            if measured[label]:
                lines.append(f"  {label.replace('_', ' ')}: {_text_moves(measured[label])}")
        decided = report["decided"]
        if decided is None:
            lines.append("decided: none (live comparison only)")
        else:
            doubts = [
                text
                for text, applies in (
                    ("nothing predicted was fixed", not measured["fixed"]),
                    (f"{len(measured['regressed'])} regressed", bool(measured["regressed"])),
                )
                if applies
            ]
            label_dec = (
                "KEPT by the author" + (f", although {' and '.join(doubts)}" if doubts else "")
                if decided["kept"]
                else "DROPPED by the author"
            )
            lines.append(f"decided: {label_dec}" + (f" -- {decided['note']}" if decided["note"] else ""))
        counts = summary["counts"]
        lines.append(
            f"setting: {_format_setting_text(measured['setting'])}; "
            f"now {counts[PASS]} pass, {counts[FAIL]} fail, {counts[SKIP]} skip"
        )
        lines.append(
            f"provenance: results sha256 {_short(measured['results_sha256'])}, "
            f"baseline sha256 {_short(measured['baseline_sha256'])}"
        )
        if measured["setting"]["uncommitted_edits"]:
            lines.append(
                f"UNCOMMITTED EDITS in the tree behind the {' and the '.join(measured['setting']['uncommitted_edits'])} run: "
                "its revision does not name what was measured"
            )
        times = f"results {measured['results_time']} (from the {measured['results_time_from']}), prediction {attempt['predicted_at']}"
        if measured["prediction_written_after_results"]:
            lines.append(f"PREDICTION WRITTEN AFTER THE RESULTS: {times}; read it as a description, not a prediction")
        else:
            lines.append(f"{times} (clock times, not proof)")

    gates = report["gates"]
    if gates["checks"]:
        lines.append("policy gates: " + ("PASS" if gates["passed"] else "FAIL"))
        for check in gates["checks"]:
            lines.append(f"  - {check['gate']}: {'PASS' if check['passed'] else 'FAIL'} ({check['reason']})")

    related = report["related_attempts"]
    if related:
        lines += ["", f"## Related attempts in store ({len(related)})"]
        for rel in related:
            dec = "not measured" if rel["decision"] is None else f"{rel['decision']} by author"
            note = f" -- {rel['note']}" if rel["note"] else ""
            chron = rel["chronology"].replace("_", " ")
            lines.append(f"- [{chron}] {rel['id']} ({rel['problem']}, {dec}): {rel['what']}{note}")
            lines.append(f"    matched on: {_format_matched_on_text(rel['matched_on'])}")
    return "\n".join(lines) + "\n"


def format_check_markdown(report: Mapping[str, Any]) -> str:
    attempt = report["attempt"]
    state = report["evidence_state"]
    measured = report["measured"]
    decided = report["decided"]
    summary = report["summary"]
    gates = report["gates"]

    lines = [
        f"## Wise Memory Check — {_md_code(attempt['id'])}",
        "",
        f"- **Problem:** {_md_code(attempt['problem'])}",
        f"- **Change:** {_md_escape(attempt['what'])}",
    ]
    if attempt["files"]:
        lines.append("- **Files:** " + ", ".join(_md_code(f) for f in attempt["files"]))
    lines.append(
        f"- **Evidence state:** {_md_code(state)}"
        + (" _(read-only comparison; attempt remains unmeasured in store)_" if state == "live" else "")
    )
    if gates["checks"]:
        lines.append(f"- **Policy gates:** **{'PASS' if gates['passed'] else 'FAIL'}**")

    if measured is None:
        lines += [
            "",
            f"Attempt is **not measured** (prediction written {_md_code(attempt['predicted_at'])}).",
            "",
            f"- **Predicted ({len(attempt['predicted'])}):** {_format_md_moves(attempt['predicted'])}",
        ]
    else:
        counts = summary["counts"]
        lines += [
            "",
            "| Metric | Count |",
            "| --- | ---: |",
            f"| Predicted fixed | {summary['fixed']} / {summary['predicted']} |",
            f"| Missed | {summary['missed']} |",
            f"| Already passing | {summary['already_passing']} |",
            f"| Regressed | {summary['regressed']} |",
            f"| Improved without prediction | {summary['also_improved']} |",
            f"| Total pass / fail / skip | {counts[PASS]} / {counts[FAIL]} / {counts[SKIP]} |",
            "",
        ]
        for label, heading in (
            ("fixed", "Fixed"),
            ("missed", "Missed"),
            ("already_passing", "Already passing"),
            ("regressed", "Regressed"),
            ("also_improved", "Improved without being predicted"),
        ):
            if measured[label]:
                lines.append(f"- **{heading}:** {_format_md_moves(measured[label])}")
        if decided is None:
            lines.append("- **Decision:** none _(live comparison only; not recorded in store)_")
        else:
            doubts = [
                text
                for text, applies in (
                    ("nothing predicted was fixed", not measured["fixed"]),
                    (f"{len(measured['regressed'])} regressed", bool(measured["regressed"])),
                )
                if applies
            ]
            label_dec = (
                "KEPT by the author" + (f", although {' and '.join(doubts)}" if doubts else "")
                if decided["kept"]
                else "DROPPED by the author"
            )
            note = f" — {_md_escape(decided['note'])}" if decided["note"] else ""
            lines.append(f"- **Decision:** {label_dec}{note}")
        lines.append(f"- **Setting:** {_md_escape(_format_setting_text(measured['setting']))}")
        lines.append(
            f"- **Provenance:** results sha256 {_md_code(_short(measured['results_sha256']))}, "
            f"baseline sha256 {_md_code(_short(measured['baseline_sha256']))}"
        )
        if measured["setting"]["uncommitted_edits"]:
            sides = " and the ".join(measured["setting"]["uncommitted_edits"])
            lines.append(f"- **Warning:** UNCOMMITTED EDITS in the tree behind the {sides} run")
        times = f"results {_md_code(measured['results_time'])} (from the {measured['results_time_from']}), prediction {_md_code(attempt['predicted_at'])}"
        if measured["prediction_written_after_results"]:
            lines.append(f"- **Warning:** PREDICTION WRITTEN AFTER THE RESULTS ({times}; clock times, not proof)")
        else:
            lines.append(f"- **Timing:** {times} _(clock times, not proof)_")

    if gates["checks"]:
        lines += ["", "### Policy gates", "", "| Gate | Result |", "| --- | --- |"]
        for check in gates["checks"]:
            lines.append(f"| {_md_code(check['gate'])} | {'PASS' if check['passed'] else 'FAIL'} |")
        lines.append("")
        for check in gates["checks"]:
            lines.append(f"- {_md_code(check['gate'])}: {_md_escape(check['reason'])}")

    related = report["related_attempts"]
    if related:
        lines += ["", f"### Related attempts in store ({len(related)})", ""]
        for rel in related[:MAX_MD_CASES]:
            dec = "not measured" if rel["decision"] is None else f"{rel['decision']} by author"
            note = f" — {_md_escape(rel['note'])}" if rel["note"] else ""
            chron = rel["chronology"].replace("_", " ")
            lines.append(
                f"- **[{chron}]** {_md_code(rel['id'])} ({_md_code(rel['problem'])}, {dec}): "
                f"{_md_escape(rel['what'])}{note}"
            )
            lines.append(f"  - Matched on: {_format_matched_on_md(rel['matched_on'])}")
        if len(related) > MAX_MD_CASES:
            lines.append(f"- _(+{len(related) - MAX_MD_CASES} more related attempts)_")
    return _bound_markdown("\n".join(lines) + "\n")


# -- audit: explicit-reference setting drift & store health -------------------


def audit(store: Path, *, reference_id: str | None = None, evaluator: str | None = None) -> dict[str, Any]:
    """Read-only audit of kept attempts against an optional explicit reference attempt, plus flags and unmeasured items."""

    if evaluator is not None:
        evaluator = identifier(evaluator, what="--evaluator")
    if reference_id is not None and not reference_id:
        raise SimError("--reference must name an attempt id")

    attempts = load_attempts(store)
    unmeasured_all = [attempt for attempt in attempts if attempt["measured"] is None]
    measured_all = [attempt for attempt in attempts if attempt["measured"] is not None]

    ref_attempt: dict[str, Any] | None = None
    ref_info: dict[str, Any] | None = None
    if reference_id is not None:
        found = [attempt for attempt in attempts if attempt["id"] == reference_id]
        if not found:
            raise SimError(f"no reference attempt {reference_id} in {store}")
        ref_attempt = found[0]
        if ref_attempt["measured"] is None:
            raise SimError(f"reference attempt {reference_id} is not measured")
        ref_eval = ref_attempt["measured"]["setting"]["evaluator"]
        if evaluator is not None and ref_eval != evaluator:
            raise SimError(f"reference attempt {reference_id} uses evaluator {ref_eval!r}, not {evaluator!r}")
        ref_info = {
            "id": ref_attempt["id"],
            "problem": ref_attempt["problem"],
            "measured_at": ref_attempt["measured"]["at"],
            "setting": ref_attempt["measured"]["setting"],
        }

    scoped_measured = [
        attempt for attempt in measured_all if evaluator is None or attempt["measured"]["setting"]["evaluator"] == evaluator
    ]
    scoped_kept = [attempt for attempt in scoped_measured if attempt["decided"]["kept"]]
    scoped_dropped = [attempt for attempt in scoped_measured if not attempt["decided"]["kept"]]

    different_setting: list[dict[str, Any]] | None
    if ref_attempt is None:
        different_setting = None
    else:
        ref_setting = ref_attempt["measured"]["setting"]
        different_setting = []
        for attempt in scoped_kept:
            changed, diff = _setting_diff(attempt["measured"]["setting"], ref_setting)
            if changed:
                different_setting.append({
                    "id": attempt["id"],
                    "problem": attempt["problem"],
                    "what": attempt["what"],
                    "files": list(attempt["files"]),
                    "fixed_cases": [row["id"] for row in attempt["measured"]["fixed"]],
                    "setting": attempt["measured"]["setting"],
                    "diff": diff,
                })

    flagged_kept: list[dict[str, Any]] = []
    for attempt in scoped_kept:
        flags = _attempt_flags(attempt["measured"], attempt["decided"])
        if any(bool(flags[key]) for key in ("kept_without_fix", "has_regressions", "prediction_written_after_results", "uncommitted_edits")):
            flagged_kept.append({
                "id": attempt["id"],
                "problem": attempt["problem"],
                "what": attempt["what"],
                "files": list(attempt["files"]),
                "flags": flags,
                "note": attempt["decided"]["note"],
            })

    unmeasured_rows = [
        {
            "id": attempt["id"],
            "problem": attempt["problem"],
            "what": attempt["what"],
            "files": list(attempt["files"]),
            "predicted": list(attempt["predicted"]),
            "predicted_at": attempt["predicted_at"],
            "evaluator": None,
        }
        for attempt in unmeasured_all
    ]

    dropped_groups: dict[str, list[str]] = {}
    for attempt in scoped_dropped:
        dropped_groups.setdefault(attempt["problem"], []).append(attempt["id"])
    dropped_by_problem = [
        {"problem": slug, "dropped_count": len(ids), "attempt_ids": ids}
        for slug, ids in sorted(dropped_groups.items())
    ]

    return {
        "schema": AUDIT_SCHEMA,
        "evaluator_filter": evaluator or None,
        "counts": {
            "total_in_store": len(attempts),
            "measured_in_scope": len(scoped_measured),
            "kept_in_scope": len(scoped_kept),
            "dropped_in_scope": len(scoped_dropped),
            "unmeasured_evaluator_unknown": len(unmeasured_rows),
        },
        "reference": ref_info,
        "different_setting": different_setting,
        "flagged_kept": flagged_kept,
        "unmeasured": unmeasured_rows,
        "dropped_by_problem": dropped_by_problem,
    }


def _format_diff_text(diff: Mapping[str, Any]) -> str:
    parts = []
    for scalar in ("evaluator", "benchmark"):
        if diff[scalar] is not None:
            parts.append(f"{scalar} {_short(diff[scalar]['actual'])} (ref {_short(diff[scalar]['reference'])})")
    for ns in ("instrument", "labels"):
        for key, pair in diff[ns].items():
            parts.append(f"{ns}.{key} {_short(pair['actual'])} (ref {_short(pair['reference'])})")
    return "; ".join(parts)


def format_audit_text(report: Mapping[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        "# Store audit",
        f"{counts['total_in_store']} attempt(s) in store; "
        f"{counts['measured_in_scope']} measured in scope ({counts['kept_in_scope']} kept by author, {counts['dropped_in_scope']} dropped by author); "
        f"{counts['unmeasured_evaluator_unknown']} unmeasured (evaluator unknown).",
    ]
    if report["evaluator_filter"]:
        lines.append(
            f"evaluator filter: {report['evaluator_filter']} "
            "(applies to measured attempts only; unmeasured attempts have no evaluator)"
        )
    lines.append("Lists below are non-exclusive: one kept attempt may appear under both setting drift and flags.")

    ref = report["reference"]
    if ref is None:
        lines.append("setting drift: unknown (no --reference attempt given)")
    else:
        lines.append(f"reference attempt: {ref['id']} ({_format_setting_text(ref['setting'])})")
        different = report["different_setting"]
        lines += ["", f"## Kept attempts in a different setting from {ref['id']} ({len(different)})"]
        if not different:
            lines.append("(none)")
        for item in different:
            lines.append(f"- {item['id']} [{item['problem']}]: {item['what']}")
            lines.append(f"    diff: {_format_diff_text(item['diff'])}")
            if item["files"]:
                lines.append(f"    files: {', '.join(item['files'])}")
            if item["fixed_cases"]:
                lines.append(f"    fixed cases in that run: {', '.join(_text_name(c) for c in item['fixed_cases'])}")

    lines += ["", f"## Flagged kept attempts ({len(report['flagged_kept'])})"]
    if not report["flagged_kept"]:
        lines.append("(none)")
    for item in report["flagged_kept"]:
        active = [k for k, v in item["flags"].items() if v]
        note = f" -- {item['note']}" if item["note"] else ""
        lines.append(f"- {item['id']} [{item['problem']}]: {item['what']}{note}")
        lines.append(f"    flags: {', '.join(active)}")

    lines += ["", f"## Unmeasured predictions — evaluator unknown ({len(report['unmeasured'])})"]
    if not report["unmeasured"]:
        lines.append("(none)")
    for item in report["unmeasured"]:
        lines.append(f"- {item['id']} [{item['problem']}]: {item['what']} (written {item['predicted_at']})")

    lines += ["", f"## Dropped attempts by problem ({len(report['dropped_by_problem'])})"]
    if not report["dropped_by_problem"]:
        lines.append("(none)")
    for row in report["dropped_by_problem"]:
        lines.append(f"- {row['problem']}: {row['dropped_count']} dropped ({', '.join(row['attempt_ids'])})")
    return "\n".join(lines) + "\n"


def format_audit_markdown(report: Mapping[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        "## Wise Memory — Store Audit",
        "",
        "| Scope | Count |",
        "| --- | ---: |",
        f"| Total attempts in store | {counts['total_in_store']} |",
        f"| Measured in scope | {counts['measured_in_scope']} |",
        f"| Kept by author (in scope) | {counts['kept_in_scope']} |",
        f"| Dropped by author (in scope) | {counts['dropped_in_scope']} |",
        f"| Unmeasured (evaluator unknown) | {counts['unmeasured_evaluator_unknown']} |",
        "",
        "_Lists below are non-exclusive: one kept attempt may appear in more than one section._",
    ]
    if report["evaluator_filter"]:
        lines.append(
            f"- **Evaluator filter:** {_md_code(report['evaluator_filter'])} "
            "_(measured attempts only; unmeasured attempts have no evaluator)_"
        )
    ref = report["reference"]
    if ref is None:
        lines.append("- **Setting drift:** unknown _(pass `--reference <attempt-id>` to compare against an explicit measured setting)_")
    else:
        lines.append(
            f"- **Reference attempt:** {_md_code(ref['id'])} ({_md_escape(_format_setting_text(ref['setting']))})"
        )
        different = report["different_setting"]
        lines += ["", f"### Kept attempts in a different setting ({len(different)})", ""]
        if not different:
            lines.append("_None._")
        for item in different[:MAX_MD_CASES]:
            lines.append(f"- {_md_code(item['id'])} ({_md_code(item['problem'])}): {_md_escape(item['what'])}")
            lines.append(f"  - Diff: {_md_escape(_format_diff_text(item['diff']))}")
            if item["fixed_cases"]:
                lines.append(f"  - Fixed cases in that run: {_format_md_moves(item['fixed_cases'])}")

    lines += ["", f"### Flagged kept attempts ({len(report['flagged_kept'])})", ""]
    if not report["flagged_kept"]:
        lines.append("_None._")
    for item in report["flagged_kept"][:MAX_MD_CASES]:
        active = ", ".join(_md_code(k) for k, v in item["flags"].items() if v)
        note = f" — {_md_escape(item['note'])}" if item["note"] else ""
        lines.append(f"- {_md_code(item['id'])} ({_md_code(item['problem'])}): {_md_escape(item['what'])}{note}")
        lines.append(f"  - Flags: {active}")

    lines += ["", f"### Unmeasured predictions — evaluator unknown ({len(report['unmeasured'])})", ""]
    if not report["unmeasured"]:
        lines.append("_None._")
    for item in report["unmeasured"][:MAX_MD_CASES]:
        lines.append(
            f"- {_md_code(item['id'])} ({_md_code(item['problem'])}): {_md_escape(item['what'])} "
            f"_(written {_md_code(item['predicted_at'])})_"
        )

    lines += ["", f"### Dropped attempts by problem ({len(report['dropped_by_problem'])})", ""]
    if not report["dropped_by_problem"]:
        lines.append("_None._")
    for row in report["dropped_by_problem"][:MAX_MD_CASES]:
        ids = ", ".join(_md_code(aid) for aid in row["attempt_ids"][:MAX_MD_CASES])
        lines.append(f"- {_md_code(row['problem'])}: {row['dropped_count']} dropped ({ids})")
    return _bound_markdown("\n".join(lines) + "\n")


# -- tldr: laconic before/after % & metric delta summary ----------------------


def _fmt_pct(value: float) -> str:
    rounded = round(value, 1)
    if rounded == int(rounded):
        return f"{int(rounded)}%"
    return f"{rounded:.1f}%"


def _fmt_pp(delta_pp: float) -> str:
    rounded = round(delta_pp, 1)
    if rounded == 0:
        return "0pp"
    if rounded == int(rounded):
        return f"{int(rounded):+d}pp"
    return f"{rounded:+.1f}pp"


def _fmt_metric_delta(name: str, entry: Mapping[str, Any]) -> str:
    pct = entry["delta_pct"]
    if pct is not None:
        rounded = round(pct, 1)
        if rounded == 0:
            return f"0% {name}"
        if rounded == int(rounded):
            return f"{int(rounded):+d}% {name}"
        return f"{rounded:+.1f}% {name}"
    return f"{entry['before']:g} -> {entry['after']:g} {name}"


def _compute_pass_rate(measured: Mapping[str, Any]) -> dict[str, Any]:
    counts = measured["counts"]
    total = int(counts[PASS]) + int(counts[FAIL]) + int(counts[SKIP])
    after_pass = int(counts[PASS])
    after_pct = round((after_pass / total) * 100.0, 2) if total > 0 else 0.0
    # Use before_counts only when explicitly recorded (conservative for legacy pre-0.5.0 files).
    before_pass: int | None = int(measured["before_counts"][PASS]) if "before_counts" in measured else None
    before_pct = round((before_pass / total) * 100.0, 2) if (before_pass is not None and total > 0) else None
    delta_pp = round(after_pct - before_pct, 2) if before_pct is not None else None
    return {
        "total_cases": total,
        "before_pass": before_pass,
        "after_pass": after_pass,
        "before_pct": before_pct,
        "after_pct": after_pct,
        "delta_pp": delta_pp,
    }


def _compute_metrics_delta(measured: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw = measured.get("metrics") or {}
    out: dict[str, dict[str, Any]] = {}
    for key, pair in sorted(raw.items()):
        before = pair["before"]
        after = pair["after"]
        delta_raw = after - before
        delta = round(delta_raw, 6) if math.isfinite(delta_raw) else None
        delta_pct: float | None = None
        if before > 0:
            try:
                pct_raw = ((after - before) / before) * 100.0
                if math.isfinite(pct_raw):
                    delta_pct = round(pct_raw, 2)
            except OverflowError:
                delta_pct = None
        out[key] = {"before": before, "after": after, "delta": delta, "delta_pct": delta_pct}
    return out


def tldr(
    store: Path,
    *,
    problem: str | None = None,
    files: Sequence[str] = (),
    cases: Sequence[str] = (),
    evaluator: str | None = None,
) -> dict[str, Any]:
    """Read-only laconic before/after percentage summary across recorded attempts."""

    if problem is not None and not PROBLEM_RE.fullmatch(problem):
        raise SimError("--problem is a short slug such as flaky-retry-on-timeout (a-z, 0-9, hyphens)")
    norm_files = sorted({repository_path(path) for path in files})
    norm_cases = sorted({case_name(item, what="--case") for item in cases})
    norm_eval = identifier(evaluator, what="--evaluator") if evaluator is not None else None

    attempts = load_attempts(store)
    has_selector = problem is not None or bool(norm_files) or bool(norm_cases)
    file_set, case_set = set(norm_files), set(norm_cases)

    matched: list[dict[str, Any]] = []
    for attempt in attempts:
        if has_selector:
            ok_prob = problem is not None and attempt["problem"] == problem
            ok_file = bool(set(attempt["files"]) & file_set)
            ok_case = bool(_attempt_cases(attempt) & case_set)
            if not (ok_prob or ok_file or ok_case):
                continue
        matched.append(attempt)

    unmeasured_count = sum(1 for item in matched if item["measured"] is None)
    measured_list = [item for item in matched if item["measured"] is not None]
    if norm_eval is not None:
        measured_list = [item for item in measured_list if item["measured"]["setting"]["evaluator"] == norm_eval]

    what_worked: list[dict[str, Any]] = []
    what_hurt_or_did_not_help: list[dict[str, Any]] = []

    for attempt in measured_list:
        meas = attempt["measured"]
        dec = attempt["decided"]
        pass_rate = _compute_pass_rate(meas)
        metrics = _compute_metrics_delta(meas)
        fixed_n = len(meas["fixed"])
        pred_n = len(attempt["predicted"])
        reg_n = len(meas["regressed"])
        kept = bool(dec["kept"])

        if kept and fixed_n > 0 and reg_n == 0:
            status_tag = "kept"
            bucket = what_worked
        elif not kept:
            status_tag = "dropped"
            bucket = what_hurt_or_did_not_help
        elif reg_n > 0 and fixed_n == 0:
            status_tag = "kept, 0 fixed & regressed"
            bucket = what_hurt_or_did_not_help
        elif reg_n > 0:
            status_tag = "kept, regressed"
            bucket = what_hurt_or_did_not_help
        else:
            status_tag = "kept, 0 fixed"
            bucket = what_hurt_or_did_not_help

        bucket.append({
            "id": attempt["id"],
            "problem": attempt["problem"],
            "what": attempt["what"],
            "files": list(attempt["files"]),
            "kept": kept,
            "status_tag": status_tag,
            "predicted_count": pred_n,
            "fixed_count": fixed_n,
            "missed_count": len(meas["missed"]),
            "regressed_count": reg_n,
            "pass_rate": pass_rate,
            "metrics": metrics,
            "prediction_written_after_results": bool(meas["prediction_written_after_results"]),
            "note": dec["note"],
        })

    return {
        "schema": TLDR_SCHEMA,
        "query": {"problem": problem, "files": norm_files, "cases": norm_cases, "evaluator": norm_eval},
        "counts": {
            "total_in_store": len(attempts),
            "measured_in_scope": len(measured_list),
            "worked": len(what_worked),
            "hurt_or_no_gain": len(what_hurt_or_did_not_help),
            "unmeasured_in_scope": unmeasured_count,
        },
        "what_hurt_or_did_not_help": what_hurt_or_did_not_help,
        "what_worked": what_worked,
    }


def _tldr_bullet_detail(item: Mapping[str, Any]) -> str:
    pr = item["pass_rate"]
    if pr["before_pct"] is not None:
        rate_str = f"{_fmt_pct(pr['before_pct'])} -> {_fmt_pct(pr['after_pct'])} ({_fmt_pp(pr['delta_pp'])})"
    else:
        rate_str = f"{_fmt_pct(pr['after_pct'])} pass"
    parts = [rate_str]
    if item["regressed_count"] > 0:
        parts.append(f"{item['regressed_count']} regressed")
    elif item["fixed_count"] > 0:
        parts.append(f"{item['fixed_count']}/{item['predicted_count']} fixed")
    else:
        parts.append(f"0/{item['predicted_count']} fixed")
    for mkey, mval in item["metrics"].items():
        parts.append(_fmt_metric_delta(mkey, mval))
    if item["prediction_written_after_results"]:
        parts.append("late prediction")
    return ", ".join(parts)


def format_tldr_text(report: Mapping[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        f"tldr ({counts['measured_in_scope']} measured attempt(s)"
        + (f", {counts['unmeasured_in_scope']} unmeasured" if counts["unmeasured_in_scope"] else "")
        + "):",
    ]
    if counts["measured_in_scope"] == 0:
        lines.append("(no measured attempts in scope)")
        return "\n".join(lines) + "\n"

    if report["what_hurt_or_did_not_help"]:
        lines += ["", "What hurt or didn't help:"]
        for item in report["what_hurt_or_did_not_help"]:
            lines.append(f"• \"{item['what']}\" -> {_tldr_bullet_detail(item)} ({item['status_tag']})")

    if report["what_worked"]:
        lines += ["", "What worked:"]
        for item in report["what_worked"]:
            lines.append(f"- \"{item['what']}\" -> {_tldr_bullet_detail(item)} ({item['status_tag']})")

    lines += [
        "",
        "measured = baseline vs. results in this store; kept/dropped = stated by author.",
        "audit with: wisemem audit",
    ]
    return "\n".join(lines) + "\n"


def _tldr_bullet_detail_md(item: Mapping[str, Any]) -> str:
    pr = item["pass_rate"]
    if pr["before_pct"] is not None:
        rate_str = f"{_fmt_pct(pr['before_pct'])} → {_fmt_pct(pr['after_pct'])} ({_fmt_pp(pr['delta_pp'])})"
    else:
        rate_str = f"{_fmt_pct(pr['after_pct'])} pass"
    parts = [rate_str]
    if item["regressed_count"] > 0:
        parts.append(f"{item['regressed_count']} regressed")
    elif item["fixed_count"] > 0:
        parts.append(f"{item['fixed_count']}/{item['predicted_count']} fixed")
    else:
        parts.append(f"0/{item['predicted_count']} fixed")
    for mkey, mval in item["metrics"].items():
        pct = mval["delta_pct"]
        if pct is not None:
            rounded = round(pct, 1)
            pct_s = "0%" if rounded == 0 else (f"{int(rounded):+d}%" if rounded == int(rounded) else f"{rounded:+.1f}%")
            parts.append(f"{pct_s} {_md_code(mkey)}")
        else:
            parts.append(f"{mval['before']:g} → {mval['after']:g} {_md_code(mkey)}")
    if item["prediction_written_after_results"]:
        parts.append("late prediction")
    return ", ".join(parts)


def format_tldr_markdown(report: Mapping[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        f"## Wise Memory — TL;DR ({counts['measured_in_scope']} measured"
        + (f", {counts['unmeasured_in_scope']} unmeasured" if counts["unmeasured_in_scope"] else "")
        + ")",
    ]
    if counts["measured_in_scope"] == 0:
        lines += ["", "_No measured attempts in scope._"]
        return _bound_markdown("\n".join(lines) + "\n")

    if report["what_hurt_or_did_not_help"]:
        lines += ["", "### What hurt or didn't help", ""]
        for item in report["what_hurt_or_did_not_help"][:MAX_MD_CASES]:
            lines.append(
                f"- **{_md_escape(item['what'])}** → {_tldr_bullet_detail_md(item)} _({_md_escape(item['status_tag'])})_"
            )

    if report["what_worked"]:
        lines += ["", "### What worked", ""]
        for item in report["what_worked"][:MAX_MD_CASES]:
            lines.append(
                f"- **{_md_escape(item['what'])}** → {_tldr_bullet_detail_md(item)} _({_md_escape(item['status_tag'])})_"
            )

    lines += [
        "",
        "_Measured from baseline vs. results in this store; kept/dropped stated by author. Audit with `wisemem audit`._",
    ]
    return _bound_markdown("\n".join(lines) + "\n")
