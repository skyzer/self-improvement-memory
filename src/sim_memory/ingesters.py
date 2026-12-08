"""Objective evaluator artifact ingesters for SIM.

Each ingester reads candidate and baseline artifacts ONCE (eliminating TOCTOU
between parsing and SHA-256 hashing) and converts them into an immutable
`EvalOutcome` without copying private transcripts, audio, call IDs, local
paths, or raw tracebacks into the verified ledger.

Supported formats:
  1. Skysay replay pack (`skysay.replay_pack_results.v1`) with exact
     `apps/voice/replay_judges.py:compare_to_baseline` regression semantics and
     symmetric baseline validation.
  2. Skysay workflow decision replay (`workflow_decision_replay.py`) keyed by
     `(set, case, index)` with threshold-bound evaluator identity and
     field-aware expected predicate & drift checking.
  3. Standard Pytest JUnit XML (`pytest --junitxml`) with collision-free
     test identity encoding and duplicate rejection.
  4. Generic SIM evaluation JSON (`sim.eval_result.v1`) with strict instrument
     version/digest comparability checks.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from .core import EvalOutcome, SIMError, namespace_case_id
from .privacy import (
    CASE_ID_RE,
    SHA256_RE,
    PrivacyViolationError,
    check_no_forbidden_patterns,
    validate_case_id,
    validate_extra_metrics,
    validate_optional_metadata,
)

REPLAY_PACK_RESULTS_SCHEMA = "skysay.replay_pack_results.v1"
GENERIC_EVAL_SCHEMA = "sim.eval_result.v1"

REPLAY_PASS = "pass"
REPLAY_FAIL = "fail"
REPLAY_SKIP = "skip"
VALID_REPLAY_STATUSES = frozenset({REPLAY_PASS, REPLAY_FAIL, REPLAY_SKIP})

# Exact harness-crash skip reasons from Skysay scripts/replay_pack.py.
HARNESS_CRASHED_REASONS = frozenset({
    "replaying_this_judge_raised",
    "replaying_this_case_raised",
})


def _read_bytes_and_sha256(path: Path) -> tuple[bytes, str]:
    """Read artifact bytes once and return (bytes, sha256) to prevent TOCTOU drift."""
    data = path.read_bytes()
    return data, hashlib.sha256(data).hexdigest()


def _encode_junit_case_id(classname: str, name: str) -> str:
    """Collision-free, privacy-preserving identifier for JUnit testcases.

    Literal unencoded IDs never contain `#`, `[`, `]`, or internal `::` inside
    classname/name. All other identities (including parameterized tests, names
    containing `::` or `#`, or unusual characters) encode the exact
    `(classname, name)` tuple into a `#j<16-hex>` SHA-256 digest so literal and
    encoded namespaces are strictly disjoint and tuple splits cannot collide.
    """
    if not classname.strip() and not name.strip():
        raise PrivacyViolationError("empty JUnit testcase identifier")
    raw_id = f"{classname}::{name}" if classname else name
    check_no_forbidden_patterns(classname, field="junit.classname")
    check_no_forbidden_patterns(name, field="junit.name")
    check_no_forbidden_patterns(raw_id, field="junit.testcase_id")
    simple_tuple = (
        ":" not in classname
        and ":" not in name
        and "#" not in classname
        and "#" not in name
        and "[" not in classname
        and "]" not in classname
        and "[" not in name
        and "]" not in name
    )
    if simple_tuple and CASE_ID_RE.match(raw_id):
        return validate_case_id(raw_id)
    base_name = name.split("[", 1)[0]
    base_raw = f"{classname}::{base_name}" if classname else base_name
    sanitized_base = re.sub(r"[^A-Za-z0-9_.:/@-]+", "_", base_raw).strip("_")
    if not sanitized_base or not sanitized_base[0].isalnum():
        sanitized_base = f"t_{sanitized_base}"
    tuple_bytes = json.dumps([classname, name], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(tuple_bytes).hexdigest()[:16]
    encoded = f"{sanitized_base[:132]}#j{digest}"
    return validate_case_id(encoded)


def compare_replay_statuses(
    baseline: Mapping[str, Mapping[str, str]],
    candidate: Mapping[str, Mapping[str, str]],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Exact parity with Skysay `apps/voice/replay_judges.py:compare_to_baseline`."""
    regressions: list[dict[str, str]] = []
    improvements: list[dict[str, str]] = []
    for case in sorted(baseline):
        before = baseline[case]
        after = candidate.get(case)
        if after is None:
            regressions.append({"case": case, "judge": "*", "was": "present", "now": "missing"})
            continue
        for judge in sorted(before):
            was = before[judge]
            now = after.get(judge, "missing")
            if was == REPLAY_PASS and now != REPLAY_PASS:
                regressions.append({"case": case, "judge": judge, "was": was, "now": now})
            elif was == REPLAY_FAIL and now not in (REPLAY_FAIL, REPLAY_PASS):
                regressions.append({"case": case, "judge": judge, "was": was, "now": now})
            elif was == REPLAY_SKIP and now == REPLAY_FAIL:
                regressions.append({"case": case, "judge": judge, "was": was, "now": now})
            elif was != REPLAY_PASS and now == REPLAY_PASS:
                improvements.append({"case": case, "judge": judge, "was": was, "now": now})
    return regressions, improvements


def _validate_replay_statuses_map(statuses_raw: Any, *, label: str) -> tuple[dict[str, dict[str, str]], int, int, int]:
    if not isinstance(statuses_raw, dict) or not statuses_raw:
        raise SIMError(f"{label} missing non-empty statuses map")
    clean: dict[str, dict[str, str]] = {}
    passed = failed = skipped = 0
    for case_id, judge_map in sorted(statuses_raw.items()):
        c_id = validate_case_id(str(case_id))
        if not isinstance(judge_map, dict) or not judge_map:
            raise SIMError(f"{label} case {c_id!r} has empty/invalid judge status map")
        clean[c_id] = {}
        for judge_name, status in sorted(judge_map.items()):
            j_id = validate_case_id(str(judge_name))
            st = str(status)
            if st not in VALID_REPLAY_STATUSES:
                raise SIMError(f"{label} has invalid status {st!r} for {c_id}:{j_id}")
            clean[c_id][j_id] = st
            if st == REPLAY_PASS:
                passed += 1
            elif st == REPLAY_FAIL:
                failed += 1
            else:
                skipped += 1
    return clean, passed, failed, skipped


def _find_replay_crashes(cases_raw: Any, *, prefix: str) -> list[str]:
    reasons: list[str] = []
    if isinstance(cases_raw, dict):
        for case_id, judge_rows in cases_raw.items():
            if not isinstance(judge_rows, list):
                continue
            c_id = validate_case_id(str(case_id))
            for row in judge_rows:
                if isinstance(row, dict) and row.get("reason") in HARNESS_CRASHED_REASONS:
                    raw_judge = str(row.get("judge") or "*")
                    j_tok = "__case_missing__" if raw_judge == "*" else validate_case_id(raw_judge)
                    reasons.append(f"{prefix}:{c_id}:{j_tok}")
    return reasons


def parse_replay_pack_results(
    results_path: str | Path,
    *,
    baseline_path: str | Path | None = None,
    candidate_content_sha256: str = "",
    model: str = "",
    provider: str = "",
    domain: str = "voice_replay",
    harness: str = "skysay_replay_pack",
) -> EvalOutcome:
    """Parse a `skysay.replay_pack_results.v1` JSON artifact into a public-safe EvalOutcome."""
    clean_model = validate_optional_metadata(model, field="model")
    clean_provider = validate_optional_metadata(provider, field="provider")
    clean_domain = validate_optional_metadata(domain, field="domain")
    clean_harness = validate_optional_metadata(harness, field="harness")

    path = Path(results_path).expanduser().resolve()
    raw_bytes, artifact_sha256 = _read_bytes_and_sha256(path)
    raw = json.loads(raw_bytes.decode("utf-8"))
    if raw.get("schema") != REPLAY_PACK_RESULTS_SCHEMA:
        raise SIMError(f"expected schema {REPLAY_PACK_RESULTS_SCHEMA!r}, got {raw.get('schema')!r}")

    pack = validate_case_id(str(raw.get("pack") or ""))
    manifest_sha256 = str(raw.get("manifest_sha256") or "")
    harness_sha256 = str(raw.get("harness_sha256") or "")
    revision = validate_case_id(str(raw.get("revision") or ""))
    app_root_dirty = bool(raw.get("app_root_dirty", False))

    invalid_reasons: list[str] = []
    comparable = True
    valid = True

    if not SHA256_RE.match(manifest_sha256):
        comparable = False
        invalid_reasons.append("missing_or_invalid_manifest_sha256")
    if not SHA256_RE.match(harness_sha256):
        comparable = False
        invalid_reasons.append("missing_or_invalid_harness_sha256")

    crashes = _find_replay_crashes(raw.get("cases"), prefix="harness_crashed")
    if crashes:
        valid = False
        invalid_reasons.extend(crashes)

    clean_statuses, passed, failed, skipped = _validate_replay_statuses_map(raw.get("statuses"), label="candidate")
    flat_statuses = {
        namespace_case_id(pack, f"{c_id}:{j_id}"): st
        for c_id, jmap in clean_statuses.items()
        for j_id, st in jmap.items()
    }
    total = passed + failed + skipped
    if passed == 0 and failed == 0:
        valid = False
        invalid_reasons.append("all_judges_abstained")

    candidate_ref = revision
    if app_root_dirty:
        if candidate_content_sha256 and SHA256_RE.match(candidate_content_sha256):
            candidate_ref = f"{revision[:12]}-dirty-{candidate_content_sha256[:12]}"
        else:
            comparable = False
            invalid_reasons.append("dirty_app_root_without_content_sha256")

    regressions: list[dict[str, str]] = []
    improvements: list[dict[str, str]] = []
    baseline_ref = ""
    baseline_artifact_sha256 = ""

    if baseline_path is not None:
        b_path = Path(baseline_path).expanduser().resolve()
        b_bytes, baseline_artifact_sha256 = _read_bytes_and_sha256(b_path)
        b_raw = json.loads(b_bytes.decode("utf-8"))
        if b_raw.get("schema") != REPLAY_PACK_RESULTS_SCHEMA:
            raise SIMError(f"baseline schema mismatch: {b_raw.get('schema')!r}")
        baseline_ref = validate_case_id(str(b_raw.get("revision") or ""))
        b_manifest = str(b_raw.get("manifest_sha256") or "")
        b_harness = str(b_raw.get("harness_sha256") or "")
        if str(b_raw.get("pack") or "") != pack:
            comparable = False
            invalid_reasons.append("baseline_pack_mismatch")
        if not SHA256_RE.match(b_manifest) or b_manifest != manifest_sha256:
            comparable = False
            invalid_reasons.append("baseline_manifest_sha256_mismatch")
        if not SHA256_RE.match(b_harness) or b_harness != harness_sha256:
            comparable = False
            invalid_reasons.append("baseline_harness_sha256_mismatch")
        if bool(b_raw.get("app_root_dirty", False)):
            comparable = False
            invalid_reasons.append("baseline_app_root_dirty")
        b_crashes = _find_replay_crashes(b_raw.get("cases"), prefix="baseline_harness_crashed")
        if b_crashes:
            comparable = False
            invalid_reasons.extend(b_crashes)

        b_statuses, b_pass, b_fail, _ = _validate_replay_statuses_map(b_raw.get("statuses"), label="baseline")
        if b_pass == 0 and b_fail == 0:
            comparable = False
            invalid_reasons.append("baseline_all_judges_abstained")

        regressions, improvements = compare_replay_statuses(b_statuses, clean_statuses)

        b_questions = {(c, j) for c, jm in b_statuses.items() for j in jm}
        c_questions = {(c, j) for c, jm in clean_statuses.items() for j in jm}
        if b_questions != c_questions:
            comparable = False
            invalid_reasons.append("baseline_question_set_mismatch")

    return EvalOutcome(
        evaluator_id=f"skysay.replay_pack:{harness_sha256[:12]}" if SHA256_RE.match(harness_sha256) else "skysay.replay_pack",
        benchmark_id=pack,
        benchmark_version=manifest_sha256[:16] if SHA256_RE.match(manifest_sha256) else "",
        artifact_sha256=artifact_sha256,
        candidate_ref=candidate_ref,
        baseline_ref=baseline_ref,
        baseline_artifact_sha256=baseline_artifact_sha256,
        case_statuses=flat_statuses,
        passed=passed,
        failed=failed,
        skipped=skipped,
        total=total,
        valid=valid,
        comparable=comparable,
        invalid_reasons=tuple(sorted(set(invalid_reasons))),
        regressions=tuple(regressions),
        improvements=tuple(improvements),
        harness_sha256=harness_sha256 if SHA256_RE.match(harness_sha256) else "",
        manifest_sha256=manifest_sha256 if SHA256_RE.match(manifest_sha256) else "",
        model=clean_model,
        provider=clean_provider,
        domain=clean_domain,
        harness=clean_harness,
        extra_metrics={"pass_rate": round(passed / total, 4) if total else 0.0},
    )


def _verdict_matches_expected(verdict_str: str, expected: Mapping[str, Any]) -> bool:
    """Field-aware expected predicate check for workflow_decision_replay tallies."""
    try:
        parsed = json.loads(verdict_str)
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    for key, exp_val in expected.items():
        if key not in parsed:
            return False
        actual = parsed[key]
        if isinstance(exp_val, list):
            if not isinstance(actual, list) or sorted(map(str, actual)) != sorted(map(str, exp_val)):
                return False
        elif actual != exp_val:
            return False
    return True


def _canonical_threshold_token(val: float, *, name: str) -> str:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise SIMError(f"{name} must be a finite number in (0.0, 1.0]")
    fval = float(val)
    if fval != fval or not (0.0 < fval <= 1.0):
        raise SIMError(f"{name} must be in (0.0, 1.0], got {val}")
    return format(Decimal(str(fval)).normalize(), "f")


def workflow_evaluator_id(repeats: int, pass_threshold: float, regression_drop_threshold: float) -> str:
    """Canonical evaluator ID losslessly binding repeats and scoring thresholds into pre-commitment."""
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats <= 0:
        raise SIMError(f"repeats must be a positive integer, got {repeats!r}")
    p_tok = _canonical_threshold_token(pass_threshold, name="pass_threshold")
    d_tok = _canonical_threshold_token(regression_drop_threshold, name="regression_drop_threshold")
    return f"skysay.workflow_decision_replay:{repeats}x:p{p_tok}:d{d_tok}"


def parse_workflow_decision_replay(
    results_path: str | Path,
    *,
    benchmark_id: str = "workflow_decision_replay",
    candidate_ref: str = "",
    baseline_ref: str = "",
    corpus_sha256: str = "",
    baseline_corpus_sha256: str = "",
    baseline_path: str | Path | None = None,
    pass_threshold: float = 0.8,
    regression_drop_threshold: float = 0.2,
    provider: str = "google",
    domain: str = "workflow_decision",
    harness: str = "workflow_decision_replay",
) -> EvalOutcome:
    """Parse Skysay `workflow_decision_replay.py` output keyed strictly by `(set, case, index)`."""
    _canonical_threshold_token(pass_threshold, name="pass_threshold")
    _canonical_threshold_token(regression_drop_threshold, name="regression_drop_threshold")

    clean_provider = validate_optional_metadata(provider, field="provider")
    clean_domain = validate_optional_metadata(domain, field="domain")
    clean_harness = validate_optional_metadata(harness, field="harness")
    clean_cand_ref = validate_case_id(candidate_ref) if candidate_ref else ""
    clean_base_ref = validate_case_id(baseline_ref) if baseline_ref else ""
    if clean_base_ref and baseline_path is None:
        raise SIMError("baseline_ref requires baseline_path to verify baseline evidence")

    path = Path(results_path).expanduser().resolve()
    raw_bytes, artifact_sha256 = _read_bytes_and_sha256(path)
    raw = json.loads(raw_bytes.decode("utf-8"))
    rows = raw.get("rows")
    if not isinstance(rows, list) or not rows:
        raise SIMError("workflow_decision_replay artifact missing non-empty rows[]")

    model = validate_optional_metadata(str(raw.get("model") or ""), field="model")
    repeats = int(raw.get("repeats") or 0)
    if repeats <= 0:
        raise SIMError("workflow_decision_replay artifact has invalid repeats")

    invalid_reasons: list[str] = []
    valid = True
    comparable = True
    if not clean_cand_ref:
        comparable = False
        invalid_reasons.append("missing_candidate_ref")
    if not corpus_sha256 or not SHA256_RE.match(corpus_sha256):
        comparable = False
        invalid_reasons.append("missing_or_invalid_corpus_sha256")
    if not model:
        comparable = False
        invalid_reasons.append("missing_model")

    def _score_rows(
        row_list: list[dict[str, Any]], *, expected_repeats: int, label: str
    ) -> tuple[dict[str, float], dict[str, str], dict[str, tuple[str, str, str]], list[str]]:
        rates: dict[str, float] = {}
        statuses: dict[str, str] = {}
        meta: dict[str, tuple[str, str, str]] = {}
        incomplete: list[str] = []
        for row in row_list:
            r_set = validate_case_id(str(row["set"]))
            r_case = validate_case_id(str(row["case"]))
            r_idx = int(row["index"])
            key = f"{r_set}:{r_case}:{r_idx}"
            if key in rates:
                raise SIMError(f"duplicate workflow replay row identity {key!r}")
            expected = row.get("expected")
            exp_canonical = json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            meta[key] = (str(row.get("step_id") or ""), str(row.get("kind") or "turn"), exp_canonical)

            tally = row.get("tally") or {}
            if not isinstance(tally, dict):
                raise SIMError(f"{label} row {key!r} has non-mapping tally")
            denom = 0
            matched = 0
            for v_str, raw_cnt in tally.items():
                if isinstance(raw_cnt, bool) or not isinstance(raw_cnt, int) or raw_cnt < 0:
                    raise SIMError(f"{label} row {key!r} has invalid tally count {raw_cnt!r}")
                denom += raw_cnt
                if isinstance(expected, dict) and expected and _verdict_matches_expected(v_str, expected):
                    matched += raw_cnt
            if not isinstance(expected, dict) or not expected:
                rates[key] = 0.0
                statuses[key] = REPLAY_SKIP
                continue
            if denom != expected_repeats:
                incomplete.append(f"{label}_incomplete_repeats:{key}:{denom}_of_{expected_repeats}")
            if denom <= 0:
                rates[key] = 0.0
                statuses[key] = REPLAY_SKIP
                continue
            rate = matched / denom
            rates[key] = rate
            statuses[key] = REPLAY_PASS if rate >= pass_threshold else REPLAY_FAIL
        return rates, statuses, meta, incomplete

    rates, raw_statuses, meta, cand_incomplete = _score_rows(rows, expected_repeats=repeats, label="candidate")
    if cand_incomplete:
        valid = False
        invalid_reasons.extend(cand_incomplete)
    clean_bench = validate_case_id(benchmark_id)
    flat_statuses = {namespace_case_id(clean_bench, k): v for k, v in raw_statuses.items()}
    passed = sum(1 for v in raw_statuses.values() if v == REPLAY_PASS)
    failed = sum(1 for v in raw_statuses.values() if v == REPLAY_FAIL)
    skipped = sum(1 for v in raw_statuses.values() if v == REPLAY_SKIP)
    total = len(raw_statuses)
    if passed == 0 and failed == 0:
        valid = False
        invalid_reasons.append("all_rows_abstained")

    regressions: list[dict[str, str]] = []
    improvements: list[dict[str, str]] = []
    baseline_artifact_sha256 = ""
    effective_base_ref = clean_base_ref

    if baseline_path is not None:
        b_path = Path(baseline_path).expanduser().resolve()
        b_bytes, baseline_artifact_sha256 = _read_bytes_and_sha256(b_path)
        b_raw = json.loads(b_bytes.decode("utf-8"))
        b_rows = b_raw.get("rows")
        b_repeats = int(b_raw.get("repeats") or 0)
        if not isinstance(b_rows, list) or not b_rows:
            comparable = False
            invalid_reasons.append("baseline_missing_rows")
            b_rates, b_statuses, b_meta, b_incomplete = {}, {}, {}, []
        else:
            b_rates, b_statuses, b_meta, b_incomplete = _score_rows(
                b_rows, expected_repeats=b_repeats if b_repeats > 0 else repeats, label="baseline"
            )
            if b_incomplete:
                comparable = False
                invalid_reasons.extend(b_incomplete)
            b_pass = sum(1 for v in b_statuses.values() if v == REPLAY_PASS)
            b_fail = sum(1 for v in b_statuses.values() if v == REPLAY_FAIL)
            if b_pass == 0 and b_fail == 0:
                comparable = False
                invalid_reasons.append("baseline_all_rows_abstained")
        if not effective_base_ref:
            raw_b_ref = str(b_raw.get("candidate_ref") or "").strip()
            effective_base_ref = validate_case_id(raw_b_ref) if raw_b_ref else f"artifact-{baseline_artifact_sha256[:12]}"
        b_corpus = baseline_corpus_sha256 or str(b_raw.get("corpus_sha256") or "")
        if not b_corpus:
            comparable = False
            invalid_reasons.append("missing_baseline_corpus_sha256")
        elif b_corpus != corpus_sha256:
            comparable = False
            invalid_reasons.append("baseline_corpus_sha256_mismatch")
        if b_repeats != repeats:
            comparable = False
            invalid_reasons.append("baseline_repeats_mismatch")
        if set(b_statuses) != set(raw_statuses):
            comparable = False
            invalid_reasons.append("baseline_row_set_mismatch")
        for key in sorted(b_statuses):
            if key not in raw_statuses:
                regressions.append({"case": key, "judge": "workflow_decision", "was": b_statuses[key], "now": "missing"})
                continue
            if b_meta.get(key) != meta.get(key):
                comparable = False
                invalid_reasons.append(f"row_contract_or_expected_drift:{key}")
            was, now = b_statuses[key], raw_statuses[key]
            drop = b_rates[key] - rates[key]
            if (was == REPLAY_PASS and now != REPLAY_PASS) or (was == REPLAY_FAIL and now == REPLAY_SKIP) or (was == REPLAY_SKIP and now == REPLAY_FAIL) or (drop >= regression_drop_threshold):
                regressions.append({"case": key, "judge": "workflow_decision", "was": f"{was}({b_rates[key]:.2f})", "now": f"{now}({rates[key]:.2f})"})
            elif was != REPLAY_PASS and now == REPLAY_PASS:
                improvements.append({"case": key, "judge": "workflow_decision", "was": f"{was}({b_rates[key]:.2f})", "now": f"{now}({rates[key]:.2f})"})

    return EvalOutcome(
        evaluator_id=workflow_evaluator_id(repeats, pass_threshold, regression_drop_threshold),
        benchmark_id=clean_bench,
        benchmark_version=corpus_sha256[:16] if SHA256_RE.match(corpus_sha256) else "",
        artifact_sha256=artifact_sha256,
        candidate_ref=clean_cand_ref or f"unpinned-{artifact_sha256[:12]}",
        baseline_ref=effective_base_ref,
        baseline_artifact_sha256=baseline_artifact_sha256,
        case_statuses=flat_statuses,
        passed=passed,
        failed=failed,
        skipped=skipped,
        total=total,
        valid=valid,
        comparable=comparable,
        invalid_reasons=tuple(sorted(set(invalid_reasons))),
        regressions=tuple(regressions),
        improvements=tuple(improvements),
        manifest_sha256=corpus_sha256 if SHA256_RE.match(corpus_sha256) else "",
        model=model,
        provider=clean_provider,
        domain=clean_domain,
        harness=clean_harness,
        extra_metrics={
            "mean_match_rate": round(sum(rates.values()) / len(rates), 4) if rates else 0.0,
            "repeats": repeats,
            "pass_threshold": pass_threshold,
            "regression_drop_threshold": regression_drop_threshold,
        },
    )


def parse_pytest_junit(
    xml_path: str | Path,
    *,
    benchmark_id: str,
    candidate_ref: str,
    baseline_ref: str = "",
    baseline_xml_path: str | Path | None = None,
    evaluator_id: str = "pytest.junit",
    model: str = "",
    provider: str = "",
    domain: str = "coding",
    harness: str = "",
) -> EvalOutcome:
    """Parse Pytest JUnit XML strictly as collision-free public-safe test IDs + statuses."""
    clean_model = validate_optional_metadata(model, field="model")
    clean_provider = validate_optional_metadata(provider, field="provider")
    clean_domain = validate_optional_metadata(domain, field="domain")
    clean_harness = validate_optional_metadata(harness, field="harness")
    clean_bench = validate_case_id(benchmark_id)
    clean_cand = validate_case_id(candidate_ref)
    clean_base = validate_case_id(baseline_ref) if baseline_ref else ""
    if clean_base and baseline_xml_path is None:
        raise SIMError("baseline_ref requires baseline_xml_path to verify baseline evidence")

    path = Path(xml_path).expanduser().resolve()

    def _read_cases(xml_bytes: bytes) -> dict[str, str]:
        root = ET.fromstring(xml_bytes)
        cases: dict[str, str] = {}
        for tc in root.iter("testcase"):
            cls = (tc.attrib.get("classname") or "").strip()
            name = (tc.attrib.get("name") or "").strip()
            cid = _encode_junit_case_id(cls, name)
            if cid in cases:
                raise SIMError(f"duplicate testcase identity in JUnit XML: {cid!r}")
            if tc.find("failure") is not None or tc.find("error") is not None:
                cases[cid] = REPLAY_FAIL
            elif tc.find("skipped") is not None:
                cases[cid] = REPLAY_SKIP
            else:
                cases[cid] = REPLAY_PASS
        return cases

    xml_bytes, artifact_sha256 = _read_bytes_and_sha256(path)
    raw_cases = _read_cases(xml_bytes)
    if not raw_cases:
        raise SIMError("JUnit XML contains zero testcase entries")
    flat = {namespace_case_id(clean_bench, k): v for k, v in raw_cases.items()}
    passed = sum(1 for v in raw_cases.values() if v == REPLAY_PASS)
    failed = sum(1 for v in raw_cases.values() if v == REPLAY_FAIL)
    skipped = sum(1 for v in raw_cases.values() if v == REPLAY_SKIP)
    total = len(raw_cases)
    valid = (passed + failed) > 0
    invalid_reasons = () if valid else ("all_tests_skipped",)

    regressions: list[dict[str, str]] = []
    improvements: list[dict[str, str]] = []
    baseline_artifact_sha256 = ""
    effective_base_ref = clean_base
    comparable = True
    invalid_reasons_list: list[str] = [] if valid else ["all_tests_skipped"]
    if baseline_xml_path is not None:
        b_path = Path(baseline_xml_path).expanduser().resolve()
        b_bytes, baseline_artifact_sha256 = _read_bytes_and_sha256(b_path)
        if not effective_base_ref:
            effective_base_ref = f"artifact-{baseline_artifact_sha256[:12]}"
        b_cases = _read_cases(b_bytes)
        if not b_cases:
            raise SIMError("baseline JUnit XML contains zero testcase entries")
        b_passed = sum(1 for v in b_cases.values() if v == REPLAY_PASS)
        b_failed = sum(1 for v in b_cases.values() if v == REPLAY_FAIL)
        if b_passed == 0 and b_failed == 0:
            comparable = False
            invalid_reasons_list.append("baseline_all_tests_skipped")
        regs, imps = compare_replay_statuses(
            {k: {"test": v} for k, v in b_cases.items()},
            {k: {"test": v} for k, v in raw_cases.items()},
        )
        regressions, improvements = regs, imps

    return EvalOutcome(
        evaluator_id=validate_case_id(evaluator_id),
        benchmark_id=clean_bench,
        benchmark_version="",
        artifact_sha256=artifact_sha256,
        candidate_ref=clean_cand,
        baseline_ref=effective_base_ref,
        baseline_artifact_sha256=baseline_artifact_sha256,
        case_statuses=flat,
        passed=passed,
        failed=failed,
        skipped=skipped,
        total=total,
        valid=valid,
        comparable=comparable,
        invalid_reasons=tuple(sorted(set(invalid_reasons_list))),
        regressions=tuple(regressions),
        improvements=tuple(improvements),
        model=clean_model,
        provider=clean_provider,
        domain=clean_domain,
        harness=clean_harness,
        extra_metrics={"pass_rate": round(passed / total, 4) if total else 0.0},
    )


def parse_eval_json(
    eval_path: str | Path,
    *,
    baseline_path: str | Path | None = None,
) -> EvalOutcome:
    """Parse a generic `sim.eval_result.v1` benchmark JSON file with strict pin checking."""
    path = Path(eval_path).expanduser().resolve()
    raw_bytes, artifact_sha256 = _read_bytes_and_sha256(path)
    raw = json.loads(raw_bytes.decode("utf-8"))
    if raw.get("schema") != GENERIC_EVAL_SCHEMA:
        raise SIMError(f"expected schema {GENERIC_EVAL_SCHEMA!r}, got {raw.get('schema')!r}")
    bench = validate_case_id(str(raw["benchmark_id"]))
    evaluator = validate_case_id(str(raw["evaluator_id"]))
    cand = validate_case_id(str(raw["candidate_ref"]))
    bench_ver = validate_optional_metadata(str(raw.get("benchmark_version") or ""), field="benchmark_version", max_len=64)
    harness_sha = str(raw.get("harness_sha256") or "").strip()
    manifest_sha = str(raw.get("manifest_sha256") or "").strip()
    clean_model = validate_optional_metadata(str(raw.get("model") or ""), field="model")
    clean_provider = validate_optional_metadata(str(raw.get("provider") or ""), field="provider")
    clean_domain = validate_optional_metadata(str(raw.get("domain") or ""), field="domain")
    clean_harness = validate_optional_metadata(str(raw.get("harness") or ""), field="harness")
    clean_metrics = validate_extra_metrics(raw.get("metrics") or {}, public_safe=True)

    def _validate_cases(cases_obj: Any, *, label: str) -> dict[str, str]:
        if not isinstance(cases_obj, dict) or not cases_obj:
            raise SIMError(f"{label} eval JSON missing non-empty cases dict")
        cleaned: dict[str, str] = {}
        for k, v in sorted(cases_obj.items()):
            cid = validate_case_id(str(k))
            st = str(v)
            if st not in VALID_REPLAY_STATUSES:
                raise SIMError(f"{label} invalid status {st!r} for case {cid!r}")
            cleaned[cid] = st
        return cleaned

    clean_cases = _validate_cases(raw.get("cases"), label="candidate")
    flat = {namespace_case_id(bench, k): v for k, v in clean_cases.items()}
    passed = sum(1 for v in clean_cases.values() if v == REPLAY_PASS)
    failed = sum(1 for v in clean_cases.values() if v == REPLAY_FAIL)
    skipped = sum(1 for v in clean_cases.values() if v == REPLAY_SKIP)
    total = len(clean_cases)
    valid = (passed + failed) > 0
    invalid_reasons: list[str] = [] if valid else ["all_cases_skipped"]
    comparable = True

    if harness_sha and not SHA256_RE.match(harness_sha):
        comparable = False
        invalid_reasons.append("invalid_harness_sha256")
    if manifest_sha and not SHA256_RE.match(manifest_sha):
        comparable = False
        invalid_reasons.append("invalid_manifest_sha256")

    regressions: list[dict[str, str]] = []
    improvements: list[dict[str, str]] = []
    baseline_ref = ""
    baseline_artifact_sha256 = ""

    if baseline_path is not None:
        b_path = Path(baseline_path).expanduser().resolve()
        b_bytes, baseline_artifact_sha256 = _read_bytes_and_sha256(b_path)
        b_raw = json.loads(b_bytes.decode("utf-8"))
        if b_raw.get("schema") != GENERIC_EVAL_SCHEMA:
            raise SIMError(f"baseline schema mismatch: {b_raw.get('schema')!r}")
        baseline_ref = validate_case_id(str(b_raw.get("candidate_ref") or ""))
        b_ver = validate_optional_metadata(str(b_raw.get("benchmark_version") or ""), field="baseline.benchmark_version", max_len=64)
        b_harness_sha = str(b_raw.get("harness_sha256") or "").strip()
        b_manifest_sha = str(b_raw.get("manifest_sha256") or "").strip()

        if b_raw.get("benchmark_id") != bench or b_raw.get("evaluator_id") != evaluator:
            comparable = False
            invalid_reasons.append("baseline_instrument_mismatch")
        if b_ver != bench_ver:
            comparable = False
            invalid_reasons.append("baseline_benchmark_version_mismatch")
        if b_manifest_sha != manifest_sha:
            comparable = False
            invalid_reasons.append("baseline_manifest_sha256_mismatch")
        if b_harness_sha != harness_sha:
            comparable = False
            invalid_reasons.append("baseline_harness_sha256_mismatch")
        if b_manifest_sha and not SHA256_RE.match(b_manifest_sha):
            comparable = False
            invalid_reasons.append("invalid_baseline_manifest_sha256")
        if b_harness_sha and not SHA256_RE.match(b_harness_sha):
            comparable = False
            invalid_reasons.append("invalid_baseline_harness_sha256")

        b_cases = _validate_cases(b_raw.get("cases"), label="baseline")
        if sum(1 for v in b_cases.values() if v != REPLAY_SKIP) == 0:
            comparable = False
            invalid_reasons.append("baseline_all_cases_skipped")
        regs, imps = compare_replay_statuses(
            {k: {"case": v} for k, v in b_cases.items()},
            {k: {"case": v} for k, v in clean_cases.items()},
        )
        regressions, improvements = regs, imps

    return EvalOutcome(
        evaluator_id=evaluator,
        benchmark_id=bench,
        benchmark_version=bench_ver,
        artifact_sha256=artifact_sha256,
        candidate_ref=cand,
        baseline_ref=baseline_ref,
        baseline_artifact_sha256=baseline_artifact_sha256,
        case_statuses=flat,
        passed=passed,
        failed=failed,
        skipped=skipped,
        total=total,
        valid=valid,
        comparable=comparable,
        invalid_reasons=tuple(sorted(set(invalid_reasons))),
        regressions=tuple(regressions),
        improvements=tuple(improvements),
        harness_sha256=harness_sha if SHA256_RE.match(harness_sha) else "",
        manifest_sha256=manifest_sha if SHA256_RE.match(manifest_sha) else "",
        model=clean_model,
        provider=clean_provider,
        domain=clean_domain,
        harness=clean_harness,
        extra_metrics=clean_metrics,
    )
