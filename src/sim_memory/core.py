"""Core Self-Improvement Memory (SIM) store implementing arXiv:2611.18856v1.

Stores four strictly separated JSON artifacts under one canonical store directory:
  1. ledger.json     - ONLY verified, evaluator-measured SIM records.
  2. proposals.json  - Immutable pre-commitment envelopes awaiting objective eval.
  3. quarantine.json - Legacy imports, manual notes, and non-comparable runs.
  4. directives.json - Compact, bounded operational facts/preferences/constraints.

All mutations execute inside a single bounded `store_lock` transaction with
fixed file ordering (`ledger -> proposals -> quarantine -> directives`) and
atomic writes. Locks are NEVER held during LLM calls or evaluator runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .locking import atomic_write_json, read_json_if_exists, store_lock
from .privacy import (
    SHA256_RE,
    PrivacyViolationError,
    normalize_file_list,
    sanitize_prose_for_quarantine,
    validate_case_id,
    validate_extra_metrics,
    validate_optional_metadata,
    validate_optional_uuid,
    validate_public_prose,
    validate_quarantine_provenance,
)

LEDGER_SCHEMA = "sim.ledger.v1"
PROPOSALS_SCHEMA = "sim.proposals.v1"
QUARANTINE_SCHEMA = "sim.quarantine.v1"
DIRECTIVES_SCHEMA = "sim.directives.v1"

# Exact prompt rules distilled from Appendix D.2 of arXiv:2611.18856v1.
APPENDIX_D2_GUIDANCE: tuple[str, ...] = (
    "1. Treat SIM entries as prior experience, with flexibility to choose a different edit.",
    "2. Check the domain, benchmark, model, and harness provenance behind every entry before relying on it.",
    "3. Start with an existing problem diagnosis when it explains the current failure.",
    "4. Reuse the rationale and reassess the concrete implementation after any benchmark or model change.",
    "5. Revise, replace, or remove an inherited harness modification when new target evidence warrants it.",
    "6. Revisit an already-tested direction only when new evidence justifies trying it again.",
    "7. Open a new problem entry when existing diagnoses do not explain the failure.",
    "8. Weight task-specific evidence higher in similar settings and lower when benchmark or model changes.",
)

VALID_DIRECTIVE_CATEGORIES = frozenset({"fact", "preference", "constraint", "decoy"})
VALID_RENDER_MODES = frozenset({"paper", "full", "audit"})


class SIMError(ValueError):
    """Base error for SIM invariant violations."""


class ConflictError(SIMError):
    """Raised on conflicting re-ingestion or envelope mismatch."""


class NotFoundError(SIMError):
    """Raised when a referenced problem, proposal, or directive does not exist."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_problem_name(name: str) -> str:
    """Deterministic problem-name normalization for exact-text deduplication."""
    cleaned = re.sub(r"\s+", " ", (name or "").strip().lower())
    if not cleaned:
        raise SIMError("problem name must be non-empty")
    return cleaned


def namespace_case_id(benchmark_id: str, case_id: str) -> str:
    """Namespace a case ID by benchmark so cross-pack carries never collide."""
    bench = validate_case_id(benchmark_id)
    case = validate_case_id(case_id)
    prefix = f"{bench}::"
    return case if case.startswith(prefix) else f"{prefix}{case}"


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def resolve_store_dir(
    *,
    explicit_store: str | Path | None = None,
    workspace: str | Path | None = None,
    global_root: str | Path | None = None,
) -> Path:
    """Resolve canonical SIM store directory.

    Precedence:
      1. Explicit `--store` path.
      2. Explicit `SIM_STORE_DIR` env var (when `workspace` is omitted).
      3. Canonical workspace store `<git-common-root>/.sim` when inside a git repo
         (so sibling worktrees share canonical repo identity unless overridden), or
         `<workspace>/.sim` for a non-git directory.
      4. Global root `~/.sim/global`.
    """
    if explicit_store is not None:
        return Path(explicit_store).expanduser().resolve()
    if workspace is None and os.environ.get("SIM_STORE_DIR"):
        return Path(os.environ["SIM_STORE_DIR"]).expanduser().resolve()
    if workspace is not None:
        ws = Path(workspace).expanduser().resolve()
        common = _git_common_root(ws)
        return (common or ws) / ".sim"
    root = Path(global_root).expanduser().resolve() if global_root else (Path.home() / ".sim")
    return root / "global"


def _git_common_root(path: Path) -> Path | None:
    """Return the main repository root shared by git worktrees, or None."""
    target = path if path.is_dir() else path.parent
    try:
        res = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--git-common-dir"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    common_raw = res.stdout.strip()
    if not common_raw:
        return None
    common = Path(common_raw)
    if not common.is_absolute():
        common = (target / common).resolve()
    else:
        common = common.resolve()
    if common.name == ".git":
        return common.parent
    return None


@dataclass(frozen=True)
class EvalOutcome:
    """Structured objective result produced by a verified evaluator ingester."""

    evaluator_id: str
    benchmark_id: str
    benchmark_version: str
    artifact_sha256: str
    candidate_ref: str
    baseline_ref: str
    case_statuses: Mapping[str, str]  # namespaced_case_id -> "pass" | "fail" | "skip"
    passed: int
    failed: int
    skipped: int
    total: int
    valid: bool
    comparable: bool
    invalid_reasons: tuple[str, ...] = ()
    regressions: tuple[dict[str, str], ...] = ()
    improvements: tuple[dict[str, str], ...] = ()
    harness_sha256: str = ""
    manifest_sha256: str = ""
    baseline_artifact_sha256: str = ""
    model: str = ""
    provider: str = ""
    domain: str = ""
    harness: str = ""
    extra_metrics: Mapping[str, float | int | bool | str] = field(default_factory=dict)


class SIMStore:
    """Transactional, locked manager for a canonical SIM store directory."""

    def __init__(
        self,
        store_dir: str | Path,
        *,
        public_safe: bool = True,
        lock_timeout: float = 10.0,
    ) -> None:
        self.store_dir = Path(store_dir).expanduser().resolve()
        self.public_safe = public_safe
        self.lock_timeout = lock_timeout
        self.ledger_path = self.store_dir / "ledger.json"
        self.proposals_path = self.store_dir / "proposals.json"
        self.quarantine_path = self.store_dir / "quarantine.json"
        self.directives_path = self.store_dir / "directives.json"

    # -- initialization & raw load/save (only called under store_lock) ------

    def _validate_meta(self, value: str, *, field: str, max_len: int = 120) -> str:
        if self.public_safe:
            return validate_optional_metadata(value, field=field, max_len=max_len)
        if not isinstance(value, str):
            raise PrivacyViolationError(f"{field} must be a string")
        cleaned = value.strip()
        return cleaned[:max_len]

    def _empty_ledger(self, *, domain: str = "", benchmark: str = "", model: str = "", provider: str = "") -> dict[str, Any]:
        return {
            "schema": LEDGER_SCHEMA,
            "ledger_id": str(uuid.uuid4()),
            "public_safe": self.public_safe,
            "store_revision": 0,
            "created_at": _utc_now(),
            "next_id": 1,
            "current_context": {
                "domain": self._validate_meta(domain, field="domain"),
                "benchmark": self._validate_meta(benchmark, field="benchmark"),
                "model": self._validate_meta(model, field="model"),
                "provider": self._validate_meta(provider, field="provider"),
            },
            "carried_from": [],
            "aliases": {},
            "problems": [],
        }

    def _empty_proposals(self) -> dict[str, Any]:
        return {
            "schema": PROPOSALS_SCHEMA,
            "store_revision": 0,
            "next_proposal_id": 1,
            "proposals": {},
        }

    def _empty_quarantine(self) -> dict[str, Any]:
        return {
            "schema": QUARANTINE_SCHEMA,
            "store_revision": 0,
            "items": [],
        }

    def _empty_directives(self) -> dict[str, Any]:
        return {
            "schema": DIRECTIVES_SCHEMA,
            "store_revision": 0,
            "next_directive_id": 1,
            "max_active": 80,
            "directives": [],
        }

    def _load_ledger_unlocked(self) -> dict[str, Any]:
        data = read_json_if_exists(self.ledger_path)
        if data is None:
            return self._empty_ledger()
        if data.get("schema") != LEDGER_SCHEMA:
            raise SIMError(f"unexpected ledger schema: {data.get('schema')!r}")
        return data

    def _load_proposals_unlocked(self) -> dict[str, Any]:
        data = read_json_if_exists(self.proposals_path)
        if data is None:
            return self._empty_proposals()
        if data.get("schema") != PROPOSALS_SCHEMA:
            raise SIMError(f"unexpected proposals schema: {data.get('schema')!r}")
        return data

    def _load_quarantine_unlocked(self) -> dict[str, Any]:
        data = read_json_if_exists(self.quarantine_path)
        if data is None:
            return self._empty_quarantine()
        if data.get("schema") != QUARANTINE_SCHEMA:
            raise SIMError(f"unexpected quarantine schema: {data.get('schema')!r}")
        return data

    def _load_directives_unlocked(self) -> dict[str, Any]:
        data = read_json_if_exists(self.directives_path)
        if data is None:
            return self._empty_directives()
        if data.get("schema") != DIRECTIVES_SCHEMA:
            raise SIMError(f"unexpected directives schema: {data.get('schema')!r}")
        return data

    def init(
        self,
        *,
        domain: str = "",
        benchmark: str = "",
        model: str = "",
        provider: str = "",
    ) -> dict[str, Any]:
        """Idempotently initialize all four SIM store files."""
        clean_domain = self._validate_meta(domain, field="domain")
        clean_benchmark = self._validate_meta(benchmark, field="benchmark")
        clean_model = self._validate_meta(model, field="model")
        clean_provider = self._validate_meta(provider, field="provider")
        with store_lock(self.store_dir, timeout_seconds=self.lock_timeout):
            ledger = read_json_if_exists(self.ledger_path)
            if ledger is None:
                ledger = self._empty_ledger(
                    domain=clean_domain, benchmark=clean_benchmark, model=clean_model, provider=clean_provider
                )
                atomic_write_json(self.ledger_path, ledger)
            if read_json_if_exists(self.proposals_path) is None:
                atomic_write_json(self.proposals_path, self._empty_proposals())
            if read_json_if_exists(self.quarantine_path) is None:
                atomic_write_json(self.quarantine_path, self._empty_quarantine())
            if read_json_if_exists(self.directives_path) is None:
                atomic_write_json(self.directives_path, self._empty_directives())
            return ledger

    # -- problem resolution & deterministic exact-name merge ----------------

    def _resolve_alias(self, ledger: dict[str, Any], problem_id: str) -> str:
        aliases = ledger.get("aliases", {})
        cur = problem_id
        seen: set[str] = set()
        while cur in aliases and cur not in seen:
            seen.add(cur)
            cur = aliases[cur]
        return cur

    def _find_problem_by_id(self, ledger: dict[str, Any], problem_id: str) -> dict[str, Any] | None:
        canonical = self._resolve_alias(ledger, problem_id)
        for prob in ledger["problems"]:
            if prob["id"] == canonical:
                return prob
        return None

    def _find_problem_by_normalized_name(self, ledger: dict[str, Any], norm: str) -> dict[str, Any] | None:
        for prob in ledger["problems"]:
            if prob.get("normalized_name") == norm:
                return prob
        return None

    def _ensure_problem(
        self,
        ledger: dict[str, Any],
        *,
        problem_id: str | None,
        problem_name: str | None,
        opened_round: int,
    ) -> dict[str, Any]:
        if problem_id:
            existing = self._find_problem_by_id(ledger, problem_id)
            if existing is not None:
                return existing
            if not problem_name:
                raise NotFoundError(f"problem {problem_id!r} not found and no problem_name supplied")
        if not problem_name:
            raise SIMError("either an existing problem_id or a problem_name is required")
        clean_name = (
            validate_public_prose(problem_name, field="problem_name", max_len=240)
            if self.public_safe
            else problem_name.strip()
        )
        norm = normalize_problem_name(clean_name)
        by_name = self._find_problem_by_normalized_name(ledger, norm)
        if by_name is not None:
            return by_name
        pid = f"P{ledger['next_id']}"
        ledger["next_id"] += 1
        prob = {
            "id": pid,
            "name": clean_name,
            "normalized_name": norm,
            "opened_round": opened_round,
            "opened_at": _utc_now(),
            "attempts": [],
        }
        ledger["problems"].append(prob)
        return prob

    def merge_problems(self, source_id: str, target_id: str) -> dict[str, Any]:
        """Deterministically merge source_id into target_id while preserving full attempt history."""
        with store_lock(self.store_dir, timeout_seconds=self.lock_timeout):
            ledger = self._load_ledger_unlocked()
            src = self._find_problem_by_id(ledger, source_id)
            dst = self._find_problem_by_id(ledger, target_id)
            if src is None:
                raise NotFoundError(f"source problem {source_id!r} not found")
            if dst is None:
                raise NotFoundError(f"target problem {target_id!r} not found")
            if src["id"] == dst["id"]:
                return dst
            existing_uuids = {a["attempt_uuid"] for a in dst["attempts"]}
            for att in src["attempts"]:
                if att["attempt_uuid"] not in existing_uuids:
                    dst["attempts"].append(att)
                    existing_uuids.add(att["attempt_uuid"])
            dst["attempts"].sort(key=lambda a: (a.get("recorded_at", ""), a.get("round", 0), a["attempt_uuid"]))
            ledger["aliases"][src["id"]] = dst["id"]
            # Re-point transitive aliases to canonical target.
            for k, v in list(ledger["aliases"].items()):
                if v == src["id"]:
                    ledger["aliases"][k] = dst["id"]
            ledger["problems"] = [p for p in ledger["problems"] if p["id"] != src["id"]]
            ledger["store_revision"] += 1
            atomic_write_json(self.ledger_path, ledger)
            return dst

    # -- Phase 1: Immutable Pre-Commitment Proposal -------------------------

    def propose(
        self,
        *,
        what: str,
        files: Sequence[str],
        predicted: Sequence[str],
        benchmark_id: str,
        evaluator_id: str,
        candidate_ref: str,
        baseline_ref: str = "",
        patch_sha256: str = "",
        problem_id: str | None = None,
        problem_name: str | None = None,
        round_num: int = 1,
        run_id: str = "",
        domain: str = "",
        model: str = "",
        provider: str = "",
        harness: str = "",
        sample: str = "",
        supersedes_attempt_uuid: str | None = None,
    ) -> dict[str, Any]:
        """Create an immutable pre-commitment proposal envelope BEFORE evaluation."""
        clean_what = (
            validate_public_prose(what, field="what")
            if self.public_safe
            else what.strip()
        )
        if not clean_what:
            raise SIMError("what must be non-empty")
        clean_files = normalize_file_list(files, public_safe=self.public_safe)
        if not predicted:
            raise SIMError("predicted must list at least one case/task ID before evaluation")
        clean_bench = validate_case_id(benchmark_id)
        clean_eval = validate_case_id(evaluator_id)
        clean_predicted = sorted({namespace_case_id(clean_bench, c) for c in predicted})
        clean_cand = validate_case_id(candidate_ref)
        clean_base = validate_case_id(baseline_ref) if baseline_ref else ""
        clean_run_id = self._validate_meta(run_id, field="run_id")
        clean_domain = self._validate_meta(domain, field="domain")
        clean_model = self._validate_meta(model, field="model")
        clean_provider = self._validate_meta(provider, field="provider")
        clean_harness = self._validate_meta(harness, field="harness")
        clean_sample = self._validate_meta(sample, field="sample")
        clean_supersedes = validate_optional_uuid(supersedes_attempt_uuid, field="supersedes_attempt_uuid")
        if patch_sha256 and not SHA256_RE.match(patch_sha256):
            raise SIMError("patch_sha256 must be a 64-char lowercase hex sha256 digest")

        with store_lock(self.store_dir, timeout_seconds=self.lock_timeout):
            ledger = self._load_ledger_unlocked()
            proposals_doc = self._load_proposals_unlocked()

            resolved_pid: str | None = None
            resolved_pname: str = ""
            if problem_id:
                existing = self._find_problem_by_id(ledger, problem_id)
                if existing is None and not problem_name:
                    raise NotFoundError(f"problem {problem_id!r} not found")
                if existing is not None:
                    resolved_pid = existing["id"]
                    resolved_pname = existing["name"]
            if not resolved_pname:
                if not problem_name:
                    raise SIMError("either existing problem_id or problem_name is required")
                resolved_pname = (
                    validate_public_prose(problem_name, field="problem_name", max_len=240)
                    if self.public_safe
                    else problem_name.strip()
                )
                norm = normalize_problem_name(resolved_pname)
                existing_by_name = self._find_problem_by_normalized_name(ledger, norm)
                if existing_by_name is not None:
                    resolved_pid = existing_by_name["id"]
                    resolved_pname = existing_by_name["name"]

            proposal_id = f"PROP-{proposals_doc['next_proposal_id']}"
            proposals_doc["next_proposal_id"] += 1
            attempt_uuid = str(uuid.uuid4())
            proposed_at = _utc_now()
            effective_run_id = clean_run_id or f"run-{ledger['ledger_id'][:8]}-r{round_num}"
            ctx = ledger.get("current_context", {})

            envelope_body = {
                "proposal_id": proposal_id,
                "attempt_uuid": attempt_uuid,
                "ledger_id": ledger["ledger_id"],
                "run_id": effective_run_id,
                "round": int(round_num),
                "sample": clean_sample,
                "problem_id": resolved_pid,
                "problem_name": resolved_pname,
                "what": clean_what,
                "files": clean_files,
                "patch_sha256": patch_sha256,
                "baseline_ref": clean_base,
                "candidate_ref": clean_cand,
                "benchmark_id": clean_bench,
                "evaluator_id": clean_eval,
                "predicted": clean_predicted,
                "supersedes_attempt_uuid": clean_supersedes,
                "provenance": {
                    "domain": clean_domain or self._validate_meta(str(ctx.get("domain") or ""), field="domain"),
                    "benchmark": clean_bench,
                    "model": clean_model or self._validate_meta(str(ctx.get("model") or ""), field="model"),
                    "provider": clean_provider or self._validate_meta(str(ctx.get("provider") or ""), field="provider"),
                    "harness": clean_harness,
                },
                "proposed_at": proposed_at,
            }
            envelope_sha256 = _canonical_sha256(envelope_body)
            envelope = {
                **envelope_body,
                "envelope_sha256": envelope_sha256,
                "status": "pending",
                "ingested_artifact_sha256": None,
            }
            proposals_doc["proposals"][proposal_id] = envelope
            proposals_doc["store_revision"] += 1
            atomic_write_json(self.proposals_path, proposals_doc)
            return envelope

    # -- Phase 2: Objective Evaluated Ingestion -----------------------------

    @staticmethod
    def _find_by_attempt_uuid(
        ledger: dict[str, Any], quarantine_doc: dict[str, Any], attempt_uuid: str
    ) -> tuple[str, dict[str, Any], str | None] | None:
        for prob in ledger["problems"]:
            for att in prob["attempts"]:
                if att.get("attempt_uuid") == attempt_uuid:
                    return ("ledger", att, prob["id"])
        for item in quarantine_doc["items"]:
            if item.get("attempt_uuid") == attempt_uuid:
                return ("quarantine", item, None)
        return None

    def record_evaluated_outcome(
        self,
        *,
        proposal_id: str,
        outcome: EvalOutcome,
        accepted: bool,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Bind an objective EvalOutcome to a pre-committed proposal envelope.

        - Verifies envelope integrity (`envelope_sha256`) and experiment binding
          (`benchmark_id`, `evaluator_id`, `candidate_ref`, and `baseline_ref` +
          `baseline_artifact_sha256` whenever the proposal commits a baseline).
        - Reconciles retries and interrupted commits strictly by immutable
          globally unique `attempt_uuid` (never local `proposal_id`).
        - Writes destination (`ledger.json` or `quarantine.json`) BEFORE
          finalizing `proposals.json` so crash recovery is idempotent with zero
          duplicates and zero lost quarantine items.
        """
        if not isinstance(outcome, EvalOutcome):
            raise SIMError("outcome must be a verified EvalOutcome instance")
        if not SHA256_RE.match(outcome.artifact_sha256):
            raise SIMError("outcome.artifact_sha256 must be a 64-char lowercase hex sha256 digest")
        if outcome.baseline_artifact_sha256 and not SHA256_RE.match(outcome.baseline_artifact_sha256):
            raise SIMError("outcome.baseline_artifact_sha256 must be a 64-char lowercase hex sha256 digest")
        if outcome.harness_sha256 and not SHA256_RE.match(outcome.harness_sha256):
            raise SIMError("outcome.harness_sha256 must be a 64-char lowercase hex sha256 digest")
        if outcome.manifest_sha256 and not SHA256_RE.match(outcome.manifest_sha256):
            raise SIMError("outcome.manifest_sha256 must be a 64-char lowercase hex sha256 digest")

        with store_lock(self.store_dir, timeout_seconds=self.lock_timeout):
            ledger = self._load_ledger_unlocked()
            proposals_doc = self._load_proposals_unlocked()
            quarantine_doc = self._load_quarantine_unlocked()

            envelope = proposals_doc["proposals"].get(proposal_id)
            if envelope is None:
                raise NotFoundError(f"proposal {proposal_id!r} not found")

            # Verify immutable envelope integrity before trusting its pre-commitment.
            envelope_body = {
                k: v
                for k, v in envelope.items()
                if k not in ("envelope_sha256", "status", "ingested_artifact_sha256", "evaluated_at")
            }
            recomputed = _canonical_sha256(envelope_body)
            if recomputed != envelope.get("envelope_sha256"):
                raise ConflictError(
                    f"proposal {proposal_id} failed envelope_sha256 integrity check (tampered pre-commitment)"
                )

            attempt_uuid = envelope["attempt_uuid"]

            # Reconcile first by immutable globally unique attempt_uuid (handles both
            # clean idempotent retries AND recovery after a crash before proposals.json update).
            existing = self._find_by_attempt_uuid(ledger, quarantine_doc, attempt_uuid)
            if existing is not None:
                dest, rec, pid = existing
                if rec.get("artifact_sha256") != outcome.artifact_sha256:
                    raise ConflictError(
                        f"proposal {proposal_id} ({attempt_uuid}) was already recorded with artifact "
                        f"{rec.get('artifact_sha256')!r}; refusing conflicting artifact {outcome.artifact_sha256!r}"
                    )
                expected_status = "evaluated" if dest == "ledger" else "quarantined"
                if envelope.get("status") != expected_status or envelope.get("ingested_artifact_sha256") != outcome.artifact_sha256:
                    envelope["status"] = expected_status
                    envelope["ingested_artifact_sha256"] = outcome.artifact_sha256
                    envelope["evaluated_at"] = rec.get("recorded_at") or _utc_now()
                    proposals_doc["store_revision"] += 1
                    atomic_write_json(self.proposals_path, proposals_doc)
                if dest == "ledger":
                    return {"destination": "ledger", "problem_id": pid, "attempt": rec, "idempotent": True}
                return {"destination": "quarantine", "item": rec, "idempotent": True}

            if envelope["status"] in ("evaluated", "quarantined"):
                raise ConflictError(
                    f"proposal {proposal_id} is marked {envelope['status']} without matching record for {attempt_uuid}"
                )

            # Bind outcome strictly to pre-committed experiment identity.
            if outcome.benchmark_id != envelope["benchmark_id"]:
                raise ConflictError(
                    f"benchmark mismatch: proposal committed {envelope['benchmark_id']!r}, outcome has {outcome.benchmark_id!r}"
                )
            if outcome.evaluator_id != envelope["evaluator_id"]:
                raise ConflictError(
                    f"evaluator mismatch: proposal committed {envelope['evaluator_id']!r}, outcome has {outcome.evaluator_id!r}"
                )
            if outcome.candidate_ref != envelope["candidate_ref"]:
                raise ConflictError(
                    f"candidate_ref mismatch: proposal committed {envelope['candidate_ref']!r}, outcome has {outcome.candidate_ref!r}"
                )
            if envelope["baseline_ref"]:
                if not outcome.baseline_ref or not SHA256_RE.match(outcome.baseline_artifact_sha256):
                    raise ConflictError(
                        f"proposal committed baseline_ref {envelope['baseline_ref']!r}, but outcome omitted verified baseline artifact evidence"
                    )
                if outcome.baseline_ref != envelope["baseline_ref"]:
                    raise ConflictError(
                        f"baseline_ref mismatch: proposal committed {envelope['baseline_ref']!r}, outcome has {outcome.baseline_ref!r}"
                    )

            clean_extra_metrics = validate_extra_metrics(outcome.extra_metrics, public_safe=self.public_safe)
            clean_invalid_reasons = [
                self._validate_meta(str(r), field="invalid_reasons", max_len=240)
                for r in outcome.invalid_reasons
            ]

            # Compute fixed/missed strictly against immutable pre-committed predicted[].
            predicted = list(envelope["predicted"])
            fixed: list[str] = []
            missed: list[str] = []
            for pred_id in predicted:
                status = outcome.case_statuses.get(pred_id)
                if status == "pass":
                    fixed.append(pred_id)
                else:
                    missed.append(pred_id)

            regressed_ids_set: set[str] = set()
            clean_regressions_detail: list[dict[str, str]] = []
            for r in outcome.regressions:
                r_case = validate_case_id(str(r["case"]))
                raw_judge = str(r.get("judge") or "")
                judge_tok = "__case_missing__" if raw_judge == "*" else (validate_case_id(raw_judge) if raw_judge else "")
                suffix = f"{r_case}:{judge_tok}" if judge_tok else r_case
                regressed_ids_set.add(namespace_case_id(outcome.benchmark_id, suffix))
                clean_regressions_detail.append({
                    "case": r_case,
                    "judge": raw_judge if raw_judge == "*" else judge_tok,
                    "was": self._validate_meta(str(r.get("was", "")), field="regression.was", max_len=64),
                    "now": self._validate_meta(str(r.get("now", "")), field="regression.now", max_len=64),
                })
            regressed_ids = sorted(regressed_ids_set)

            recorded_at = _utc_now()
            raw_op_id = operation_id if operation_id is not None else _canonical_sha256(
                {"attempt_uuid": attempt_uuid, "artifact_sha256": outcome.artifact_sha256}
            )
            op_id = self._validate_meta(str(raw_op_id), field="operation_id", max_len=128)
            if not op_id:
                raise PrivacyViolationError("operation_id must be non-empty")

            provenance = {
                "run_id": self._validate_meta(str(envelope["run_id"]), field="run_id"),
                "domain": self._validate_meta(outcome.domain or str(envelope["provenance"].get("domain") or ""), field="domain"),
                "benchmark": outcome.benchmark_id,
                "benchmark_version": self._validate_meta(outcome.benchmark_version, field="benchmark_version", max_len=64),
                "evaluator_id": outcome.evaluator_id,
                "model": self._validate_meta(outcome.model or str(envelope["provenance"].get("model") or ""), field="model"),
                "provider": self._validate_meta(outcome.provider or str(envelope["provenance"].get("provider") or ""), field="provider"),
                "harness": self._validate_meta(outcome.harness or str(envelope["provenance"].get("harness") or ""), field="harness"),
                "harness_sha256": outcome.harness_sha256,
                "manifest_sha256": outcome.manifest_sha256,
                "candidate_ref": outcome.candidate_ref,
                "baseline_ref": outcome.baseline_ref,
                "baseline_artifact_sha256": outcome.baseline_artifact_sha256,
            }

            # Non-comparable or invalid evaluations NEVER enter verified ledger.json!
            if not outcome.valid or not outcome.comparable:
                q_item = {
                    "quarantine_id": f"Q-{uuid.uuid4().hex[:12]}",
                    "kind": "non_comparable_eval" if outcome.valid else "invalid_eval",
                    "proposal_id": proposal_id,
                    "attempt_uuid": attempt_uuid,
                    "envelope_sha256": envelope["envelope_sha256"],
                    "artifact_sha256": outcome.artifact_sha256,
                    "operation_id": op_id,
                    "problem_name": envelope["problem_name"],
                    "what": envelope["what"],
                    "files": envelope["files"],
                    "predicted": predicted,
                    "fixed": fixed,
                    "missed": missed,
                    "regressed": regressed_ids,
                    "regressions_detail": clean_regressions_detail,
                    "passed": outcome.passed,
                    "failed": outcome.failed,
                    "skipped": outcome.skipped,
                    "total": outcome.total,
                    "invalid_reasons": clean_invalid_reasons,
                    "provenance": provenance,
                    "recorded_at": recorded_at,
                }
                quarantine_doc["items"].append(q_item)
                quarantine_doc["store_revision"] += 1
                # Crash-safe order: write quarantine FIRST, then proposals.json.
                atomic_write_json(self.quarantine_path, quarantine_doc)
                envelope["status"] = "quarantined"
                envelope["ingested_artifact_sha256"] = outcome.artifact_sha256
                envelope["evaluated_at"] = recorded_at
                proposals_doc["store_revision"] += 1
                atomic_write_json(self.proposals_path, proposals_doc)
                return {"destination": "quarantine", "item": q_item, "idempotent": False}

            prob = self._ensure_problem(
                ledger,
                problem_id=envelope["problem_id"],
                problem_name=envelope["problem_name"],
                opened_round=envelope["round"],
            )

            attempt = {
                "attempt_uuid": attempt_uuid,
                "proposal_id": proposal_id,
                "envelope_sha256": envelope["envelope_sha256"],
                "artifact_sha256": outcome.artifact_sha256,
                "operation_id": op_id,
                "round": envelope["round"],
                "sample": envelope["sample"],
                "accepted": bool(accepted),
                "superseded_by": None,
                "needs_target_verification": False,
                "what": envelope["what"],
                "files": envelope["files"],
                "patch_sha256": envelope["patch_sha256"],
                "predicted": predicted,
                "fixed": fixed,
                "missed": missed,
                "regressed": regressed_ids,
                "regressions_detail": clean_regressions_detail,
                "passed": outcome.passed,
                "failed": outcome.failed,
                "skipped": outcome.skipped,
                "total": outcome.total,
                "validity": "valid",
                "provenance": provenance,
                "extra_metrics": clean_extra_metrics,
                "proposed_at": envelope["proposed_at"],
                "recorded_at": recorded_at,
            }

            # Mark superseded attempt if specified.
            sup_uuid = envelope.get("supersedes_attempt_uuid")
            if sup_uuid and accepted:
                for p in ledger["problems"]:
                    for prev in p["attempts"]:
                        if prev["attempt_uuid"] == sup_uuid:
                            prev["superseded_by"] = attempt["attempt_uuid"]

            prob["attempts"].append(attempt)
            ledger["store_revision"] += 1
            # Crash-safe order: write ledger FIRST, then proposals.json.
            atomic_write_json(self.ledger_path, ledger)
            envelope["status"] = "evaluated"
            envelope["ingested_artifact_sha256"] = outcome.artifact_sha256
            envelope["evaluated_at"] = recorded_at
            proposals_doc["store_revision"] += 1
            atomic_write_json(self.proposals_path, proposals_doc)
            return {"destination": "ledger", "problem_id": prob["id"], "attempt": attempt, "idempotent": False}

    # -- Quarantine & Directives --------------------------------------------

    def add_quarantine_item(
        self,
        *,
        kind: str,
        summary: str,
        source: str,
        source_sha256: str,
        problem_hint: str = "",
        provenance: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Store an unverified/legacy item strictly in quarantine.json (idempotent by dedup_key)."""
        clean_kind = validate_case_id(kind)
        clean_source = self._validate_meta(source, field="quarantine.source", max_len=160)
        if not clean_source:
            raise PrivacyViolationError("quarantine.source must be non-empty")
        if source_sha256 and not SHA256_RE.match(source_sha256):
            raise SIMError("source_sha256 must be a 64-char lowercase hex sha256 digest")
        clean_summary = sanitize_prose_for_quarantine(summary)
        clean_prov = validate_quarantine_provenance(provenance, public_safe=self.public_safe)
        dedup_key = _canonical_sha256({
            "kind": clean_kind,
            "source": clean_source,
            "source_sha256": source_sha256,
            "summary": clean_summary,
        })
        with store_lock(self.store_dir, timeout_seconds=self.lock_timeout):
            q_doc = self._load_quarantine_unlocked()
            for existing in q_doc["items"]:
                if existing.get("dedup_key") == dedup_key:
                    return existing
            item = {
                "quarantine_id": f"Q-{uuid.uuid4().hex[:12]}",
                "dedup_key": dedup_key,
                "kind": clean_kind,
                "problem_hint": sanitize_prose_for_quarantine(problem_hint, max_len=200) if problem_hint else "",
                "summary": clean_summary,
                "source": clean_source,
                "source_sha256": source_sha256,
                "provenance": clean_prov,
                "recorded_at": _utc_now(),
            }
            q_doc["items"].append(item)
            q_doc["store_revision"] += 1
            atomic_write_json(self.quarantine_path, q_doc)
            return item

    def upsert_directive(
        self,
        *,
        scope: str,
        category: str,
        summary: str,
        source: str,
        source_sha256: str = "",
        supersedes: str | None = None,
    ) -> dict[str, Any]:
        """Add or deduplicate a compact operational directive in directives.json."""
        if category not in VALID_DIRECTIVE_CATEGORIES:
            raise SIMError(f"category must be one of {sorted(VALID_DIRECTIVE_CATEGORIES)}")
        clean_scope = validate_case_id(scope)
        clean_source = self._validate_meta(source, field="directive.source", max_len=160)
        if not clean_source:
            raise PrivacyViolationError("directive.source must be non-empty")
        if source_sha256 and not SHA256_RE.match(source_sha256):
            raise SIMError("source_sha256 must be a 64-char lowercase hex sha256 digest")
        clean_summary = (
            validate_public_prose(summary, field="directive.summary", max_len=360)
            if self.public_safe
            else sanitize_prose_for_quarantine(summary, max_len=360)
        )
        dedup_key = _canonical_sha256({"scope": clean_scope, "category": category, "summary": clean_summary.lower()})

        with store_lock(self.store_dir, timeout_seconds=self.lock_timeout):
            d_doc = self._load_directives_unlocked()
            for existing in d_doc["directives"]:
                if existing.get("dedup_key") == dedup_key and existing.get("active", True):
                    return existing
            if supersedes:
                found = False
                for existing in d_doc["directives"]:
                    if existing["id"] == supersedes:
                        existing["active"] = False
                        found = True
                if not found:
                    raise NotFoundError(f"directive {supersedes!r} to supersede not found")

            active_count = sum(1 for d in d_doc["directives"] if d.get("active", True))
            max_active = int(d_doc.get("max_active", 80))
            if active_count >= max_active:
                raise SIMError(
                    f"active directives budget reached ({active_count}/{max_active}); "
                    "supersede or deactivate stale directives before adding new ones"
                )

            did = f"D{d_doc['next_directive_id']}"
            d_doc["next_directive_id"] += 1
            entry = {
                "id": did,
                "dedup_key": dedup_key,
                "scope": clean_scope,
                "category": category,
                "summary": clean_summary,
                "source": clean_source,
                "source_sha256": source_sha256,
                "supersedes": supersedes,
                "active": True,
                "updated_at": _utc_now(),
            }
            d_doc["directives"].append(entry)
            d_doc["store_revision"] += 1
            atomic_write_json(self.directives_path, d_doc)
            return entry

    def list_directives(self, *, scope: str | None = None, active_only: bool = True) -> list[dict[str, Any]]:
        with store_lock(self.store_dir, timeout_seconds=self.lock_timeout):
            d_doc = self._load_directives_unlocked()
            out = []
            for entry in d_doc["directives"]:
                if active_only and not entry.get("active", True):
                    continue
                if scope and entry.get("scope") != scope:
                    continue
                out.append(entry)
            return out

    # -- Continual Carry (Cross-Model / Cross-Dataset Transition) -----------

    def carry_to(
        self,
        dest_store: SIMStore,
        *,
        into_domain: str,
        into_benchmark: str,
        into_model: str,
        into_provider: str = "",
    ) -> dict[str, Any]:
        """Carry verified SIM ledger into a target model/benchmark setting.

        - Preserves immutable original per-attempt provenance & UUIDs.
        - Appends a transition record to `carried_from[]`.
        - Marks all inherited attempts `needs_target_verification = True` so
          source-setting passes are never mistaken for verified target fixes.
        - Does NOT copy quarantined unverified items into the target verified ledger.
        """
        if self.store_dir == dest_store.store_dir:
            raise SIMError("source and destination stores must differ for carry_to")
        c_domain = dest_store._validate_meta(into_domain, field="into_domain")
        c_bench = validate_case_id(into_benchmark)
        c_model = dest_store._validate_meta(into_model, field="into_model")
        c_provider = dest_store._validate_meta(into_provider, field="into_provider")

        # Deterministic lock order by canonical path to prevent A<->B deadlock.
        first, second = sorted([self.store_dir, dest_store.store_dir], key=str)
        with store_lock(first, timeout_seconds=self.lock_timeout), store_lock(second, timeout_seconds=dest_store.lock_timeout):
            src = self._load_ledger_unlocked()
            dst = read_json_if_exists(dest_store.ledger_path)
            if dst is None:
                dst = dest_store._empty_ledger(
                    domain=c_domain,
                    benchmark=c_bench,
                    model=c_model,
                    provider=c_provider,
                )
            elif dst.get("schema") != LEDGER_SCHEMA:
                raise SIMError(f"unexpected destination ledger schema: {dst.get('schema')!r}")

            raw_src_ctx = src.get("current_context", {})
            src_ctx = {
                "domain": dest_store._validate_meta(str(raw_src_ctx.get("domain") or ""), field="source_context.domain"),
                "benchmark": dest_store._validate_meta(str(raw_src_ctx.get("benchmark") or ""), field="source_context.benchmark"),
                "model": dest_store._validate_meta(str(raw_src_ctx.get("model") or ""), field="source_context.model"),
                "provider": dest_store._validate_meta(str(raw_src_ctx.get("provider") or ""), field="source_context.provider"),
            }
            transition = {
                "carried_at": _utc_now(),
                "source_ledger_id": src["ledger_id"],
                "source_context": src_ctx,
                "into_context": {
                    "domain": c_domain,
                    "benchmark": c_bench,
                    "model": c_model,
                    "provider": c_provider,
                },
            }
            dst["carried_from"].append(transition)
            dst["current_context"] = dict(transition["into_context"])

            existing_attempt_uuids = {
                att["attempt_uuid"]
                for p in dst["problems"]
                for att in p["attempts"]
            }

            copied_attempts = 0
            for src_prob in src["problems"]:
                dst_prob = dest_store._ensure_problem(
                    dst,
                    problem_id=None,
                    problem_name=src_prob["name"],
                    opened_round=src_prob.get("opened_round", 1),
                )
                for src_att in src_prob["attempts"]:
                    if src_att["attempt_uuid"] in existing_attempt_uuids:
                        continue
                    cloned = json.loads(json.dumps(src_att))
                    # Re-validate ALL carried fields when writing into a public_safe destination store.
                    if dest_store.public_safe:
                        cloned["what"] = validate_public_prose(str(cloned.get("what") or ""), field="carried.what")
                        cloned["files"] = normalize_file_list(cloned.get("files") or [], public_safe=True)
                        cloned["sample"] = dest_store._validate_meta(str(cloned.get("sample") or ""), field="carried.sample")
                        if cloned.get("operation_id"):
                            cloned["operation_id"] = dest_store._validate_meta(
                                str(cloned["operation_id"]), field="carried.operation_id", max_len=128
                            )
                        for list_field in ("predicted", "fixed", "missed", "regressed"):
                            cloned[list_field] = [
                                validate_case_id(str(cid)) for cid in (cloned.get(list_field) or [])
                            ]
                        clean_regs: list[dict[str, str]] = []
                        for r in cloned.get("regressions_detail") or []:
                            if not isinstance(r, Mapping):
                                raise PrivacyViolationError("carried.regressions_detail entry must be a mapping")
                            r_case = validate_case_id(str(r.get("case") or ""))
                            raw_j = str(r.get("judge") or "")
                            r_judge = "*" if raw_j == "*" else (validate_case_id(raw_j) if raw_j else "")
                            clean_regs.append({
                                "case": r_case,
                                "judge": r_judge,
                                "was": dest_store._validate_meta(str(r.get("was") or ""), field="carried.regression.was", max_len=64),
                                "now": dest_store._validate_meta(str(r.get("now") or ""), field="carried.regression.now", max_len=64),
                            })
                        cloned["regressions_detail"] = clean_regs
                        if "extra_metrics" in cloned and cloned["extra_metrics"] is not None:
                            cloned["extra_metrics"] = validate_extra_metrics(cloned["extra_metrics"], public_safe=True)
                        cprov = dict(cloned.get("provenance") or {})
                        for pkey in ("run_id", "domain", "benchmark_version", "model", "provider", "harness"):
                            if cprov.get(pkey):
                                cprov[pkey] = dest_store._validate_meta(str(cprov[pkey]), field=f"carried.provenance.{pkey}")
                        for id_key in ("benchmark", "evaluator_id", "candidate_ref", "baseline_ref"):
                            if cprov.get(id_key):
                                cprov[id_key] = validate_case_id(str(cprov[id_key]))
                        for sha_key in ("harness_sha256", "manifest_sha256", "baseline_artifact_sha256"):
                            if cprov.get(sha_key) and not SHA256_RE.match(str(cprov[sha_key])):
                                raise PrivacyViolationError(f"carried.provenance.{sha_key} must be a sha256 hex digest")
                        cloned["provenance"] = cprov
                    cloned["needs_target_verification"] = True
                    cloned["carried_from_ledger_id"] = src["ledger_id"]
                    dst_prob["attempts"].append(cloned)
                    existing_attempt_uuids.add(cloned["attempt_uuid"])
                    copied_attempts += 1

            dst["store_revision"] += 1
            atomic_write_json(dest_store.ledger_path, dst)
            if read_json_if_exists(dest_store.proposals_path) is None:
                atomic_write_json(dest_store.proposals_path, dest_store._empty_proposals())
            if read_json_if_exists(dest_store.quarantine_path) is None:
                atomic_write_json(dest_store.quarantine_path, dest_store._empty_quarantine())
            if read_json_if_exists(dest_store.directives_path) is None:
                atomic_write_json(dest_store.directives_path, dest_store._empty_directives())
            return {
                "source_ledger_id": src["ledger_id"],
                "dest_ledger_id": dst["ledger_id"],
                "problems_total": len(dst["problems"]),
                "copied_attempts": copied_attempts,
            }

    # -- Rendering & Audit --------------------------------------------------

    def render(
        self,
        *,
        mode: str = "paper",
        max_chars: int = 24000,
        include_guidance: bool = True,
    ) -> dict[str, Any]:
        """Render SIM memory deterministically for Proposer/Selector prompts.

        Modes:
          - `paper`: Exact arXiv:2611.18856v1 view — ONLY verified, evaluated,
            accepted attempts from `ledger.json`. Excludes quarantine & pending.
          - `full`: All verified evaluated attempts (accepted + rejected) from
            `ledger.json`. Excludes quarantine & pending.
          - `audit`: `full` plus clearly fenced `UNVERIFIED / QUARANTINED` and
            `PENDING PROPOSALS` appendices for human/operator inspection.
        """
        if mode not in VALID_RENDER_MODES:
            raise SIMError(f"mode must be one of {sorted(VALID_RENDER_MODES)}")

        with store_lock(self.store_dir, timeout_seconds=self.lock_timeout):
            ledger = self._load_ledger_unlocked()
            proposals_doc = self._load_proposals_unlocked()
            quarantine_doc = self._load_quarantine_unlocked()

        def _format_entries(compact_superseded: bool) -> tuple[str, int]:
            compacted = 0
            lines: list[str] = []
            lines.append("# Self-Improvement Memory (SIM)")
            ctx = ledger.get("current_context", {})
            lines.append(
                f"ledger_id={ledger['ledger_id']} rev={ledger['store_revision']} mode={mode} "
                f"context=(domain={ctx.get('domain') or '-'}, benchmark={ctx.get('benchmark') or '-'}, "
                f"model={ctx.get('model') or '-'})"
            )
            if ledger.get("carried_from"):
                hops = len(ledger["carried_from"])
                last = ledger["carried_from"][-1]
                src_ctx = last.get("source_context", {})
                lines.append(
                    f"carried_from={hops} hop(s); latest: "
                    f"{src_ctx.get('benchmark') or '-'}/{src_ctx.get('model') or '-'} -> "
                    f"{ctx.get('benchmark') or '-'}/{ctx.get('model') or '-'}"
                )
            if include_guidance:
                lines.append("")
                lines.append("## Decision Rules (Appendix D.2)")
                lines.extend(APPENDIX_D2_GUIDANCE)

            lines.append("")
            lines.append("## Verified Problem Records")
            emitted_problems = 0
            for prob in ledger["problems"]:
                attempts = [
                    a for a in prob["attempts"]
                    if (mode != "paper" or a.get("accepted") is True)
                ]
                if not attempts:
                    continue
                emitted_problems += 1
                lines.append(f"### {prob['id']}: {prob['name']} (opened_round={prob.get('opened_round', 1)})")
                for att in attempts:
                    prov = att.get("provenance", {})
                    what_text = att["what"]
                    if compact_superseded and (att.get("superseded_by") or not att.get("accepted")):
                        if len(what_text) > 140:
                            what_text = what_text[:137] + "..."
                            compacted += 1
                    flags: list[str] = []
                    flags.append("ACCEPTED" if att.get("accepted") else "REJECTED")
                    if att.get("superseded_by"):
                        flags.append(f"SUPERSEDED_BY={att['superseded_by'][:8]}")
                    if att.get("needs_target_verification"):
                        flags.append("INHERITED_UNVERIFIED_ON_TARGET")
                    if att.get("regressed"):
                        flags.append(f"REGRESSED={len(att['regressed'])}")
                    lines.append(
                        f"- [{', '.join(flags)}] round={att['round']} id={att['attempt_uuid'][:8]} "
                        f"setting=({prov.get('domain') or '-'} | {prov.get('benchmark') or '-'} | "
                        f"{prov.get('model') or '-'}) score={att['passed']}/{att['total']} "
                        f"(skipped={att.get('skipped', 0)})"
                    )
                    lines.append(f"  what: {what_text}")
                    if att.get("files"):
                        lines.append(f"  files: {', '.join(att['files'])}")
                    lines.append(
                        f"  predicted({len(att['predicted'])}): {', '.join(att['predicted']) or '-'}"
                    )
                    lines.append(
                        f"  fixed({len(att['fixed'])}): {', '.join(att['fixed']) or '-'} | "
                        f"missed({len(att['missed'])}): {', '.join(att['missed']) or '-'}"
                    )
                    if att.get("regressed"):
                        lines.append(f"  regressed({len(att['regressed'])}): {', '.join(att['regressed'])}")
            if emitted_problems == 0:
                lines.append("(no verified evaluated SIM entries yet)")

            if mode == "audit":
                pending = [p for p in proposals_doc["proposals"].values() if p.get("status") == "pending"]
                lines.append("")
                lines.append("## PENDING PROPOSALS (NOT YET EVALUATED)")
                if not pending:
                    lines.append("(none)")
                for p in pending:
                    lines.append(
                        f"- {p['proposal_id']} problem={p.get('problem_id') or 'NEW'}:{p['problem_name']} "
                        f"candidate={p['candidate_ref']} predicted={', '.join(p['predicted'])}"
                    )
                lines.append("")
                lines.append("## UNVERIFIED / QUARANTINED ITEMS (EXCLUDED FROM VERIFIED SIM)")
                q_items = quarantine_doc["items"]
                if not q_items:
                    lines.append("(none)")
                for qi in q_items[:40]:
                    lines.append(
                        f"- {qi['quarantine_id']} [{qi['kind']}] source={qi.get('source', '-')} "
                        f"summary={qi.get('summary') or qi.get('what', '')}"
                    )
                if len(q_items) > 40:
                    lines.append(f"... ({len(q_items) - 40} additional quarantined items omitted)")

            return "\n".join(lines) + "\n", compacted

        text, compacted = _format_entries(compact_superseded=False)
        overflow = len(text) > max_chars
        if overflow:
            text, compacted = _format_entries(compact_superseded=True)
            overflow = len(text) > max_chars
        return {
            "text": text,
            "chars": len(text),
            "approx_tokens": max(1, len(text) // 4),
            "overflow": overflow,
            "compacted_attempts": compacted,
            "mode": mode,
            "store_revision": ledger["store_revision"],
        }

    def render_problem_only(self, *, max_chars: int = 24000) -> dict[str, Any]:
        """Render the exact paper ablation: root-cause problem names ONLY (no attempts/outcomes/provenance)."""
        with store_lock(self.store_dir, timeout_seconds=self.lock_timeout):
            ledger = self._load_ledger_unlocked()
        lines = ["# Known Harness Problems (Problem-Only Memory)"]
        for prob in ledger["problems"]:
            if any(a.get("accepted") for a in prob["attempts"]):
                lines.append(f"- {prob['id']}: {prob['name']}")
        if len(lines) == 1:
            lines.append("(none)")
        text = "\n".join(lines) + "\n"
        return {
            "text": text[:max_chars],
            "chars": len(text),
            "approx_tokens": max(1, len(text) // 4),
            "overflow": len(text) > max_chars,
        }

    def audit(self) -> dict[str, Any]:
        """Compute actionable integrity, staleness, regression, and bloat diagnostics."""
        with store_lock(self.store_dir, timeout_seconds=self.lock_timeout):
            ledger = self._load_ledger_unlocked()
            proposals_doc = self._load_proposals_unlocked()
            quarantine_doc = self._load_quarantine_unlocked()
            directives_doc = self._load_directives_unlocked()

        pending_proposals = [p["proposal_id"] for p in proposals_doc["proposals"].values() if p.get("status") == "pending"]
        unresolved_predictions: list[dict[str, Any]] = []
        needs_target_verification: list[str] = []
        regressing_attempts: list[str] = []
        total_attempts = 0
        accepted_attempts = 0

        for prob in ledger["problems"]:
            for att in prob["attempts"]:
                total_attempts += 1
                if att.get("accepted"):
                    accepted_attempts += 1
                if att.get("missed"):
                    unresolved_predictions.append({
                        "problem_id": prob["id"],
                        "attempt_uuid": att["attempt_uuid"],
                        "missed": att["missed"],
                    })
                if att.get("needs_target_verification"):
                    needs_target_verification.append(att["attempt_uuid"])
                if att.get("regressed"):
                    regressing_attempts.append(att["attempt_uuid"])

        active_directives = sum(1 for d in directives_doc["directives"] if d.get("active", True))
        return {
            "ledger_id": ledger["ledger_id"],
            "store_revision": ledger["store_revision"],
            "problems_count": len(ledger["problems"]),
            "attempts_total": total_attempts,
            "attempts_accepted": accepted_attempts,
            "pending_proposals": pending_proposals,
            "quarantined_count": len(quarantine_doc["items"]),
            "active_directives": active_directives,
            "max_active_directives": directives_doc.get("max_active", 80),
            "unresolved_predictions_count": len(unresolved_predictions),
            "unresolved_predictions": unresolved_predictions[:20],
            "needs_target_verification_count": len(needs_target_verification),
            "regressing_attempts_count": len(regressing_attempts),
            "carried_hops": len(ledger.get("carried_from", [])),
        }
