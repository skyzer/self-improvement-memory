#!/usr/bin/env python3
"""Tier 1: Deterministic Mechanism, Contract, Privacy, Regression & Footprint Suite.

Explicitly tests SIM invariants and contract parity — NOT a mocked LLM
superiority claim (for paired LLM CRSI comparison see `evals/live_crsi_eval.py`).
"""

from __future__ import annotations

import json
import multiprocessing
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sim_memory.core import ConflictError, SIMStore
from sim_memory.ingesters import (
    GENERIC_EVAL_SCHEMA,
    REPLAY_PACK_RESULTS_SCHEMA,
    compare_replay_statuses,
    parse_eval_json,
    parse_replay_pack_results,
    parse_workflow_decision_replay,
)
from sim_memory.migrate import migrate_claude_memory_dir
from sim_memory.privacy import PrivacyViolationError, validate_public_prose


def _stress_worker(store_dir: str, worker_id: int, n_ops: int) -> None:
    sys.path.insert(0, str(ROOT / "src"))
    from sim_memory.core import SIMStore

    store = SIMStore(Path(store_dir), public_safe=True, lock_timeout=20.0)
    for i in range(n_ops):
        store.propose(
            problem_name=f"stress problem {worker_id}",
            what=f"worker {worker_id} op {i}",
            files=[f"src/worker_{worker_id}.py"],
            predicted=[f"case_{worker_id}_{i}"],
            benchmark_id="stress_v1",
            evaluator_id="stress.eval",
            candidate_ref=f"rev-w{worker_id}-{i}",
            round_num=i + 1,
        )


def run_mechanism_suite(*, legacy_memory_dir: Path | None = None, claude_mem_db: Path | None = None) -> dict[str, Any]:
    t0 = time.monotonic()
    checks: list[dict[str, Any]] = []

    def record_check(name: str, passed: bool, details: dict[str, Any]) -> None:
        checks.append({"name": name, "passed": bool(passed), "details": details})

    with tempfile.TemporaryDirectory(prefix="sim-mech-") as td:
        tmp = Path(td)

        # 1. Pre-commitment tamper resistance & experiment binding
        store = SIMStore(tmp / "s1", public_safe=True)
        store.init(domain="coding", benchmark="b1", model="m1")
        prop = store.propose(
            problem_name="completion deadlock",
            what="Cap consecutive completion rejections at 3",
            files=["src/gate.py"],
            predicted=["c1", "c2"],
            benchmark_id="b1",
            evaluator_id="eval.v1",
            candidate_ref="sha-111",
        )
        ev_ok = tmp / "ev_ok.json"
        ev_ok.write_text(json.dumps({
            "schema": GENERIC_EVAL_SCHEMA, "benchmark_id": "b1", "evaluator_id": "eval.v1",
            "candidate_ref": "sha-111", "cases": {"c1": "pass", "c2": "fail"},
        }), encoding="utf-8")
        ev_wrong = tmp / "ev_wrong.json"
        ev_wrong.write_text(json.dumps({
            "schema": GENERIC_EVAL_SCHEMA, "benchmark_id": "b1", "evaluator_id": "eval.v1",
            "candidate_ref": "sha-222", "cases": {"c1": "pass", "c2": "pass"},
        }), encoding="utf-8")

        wrong_cand_blocked = False
        try:
            store.record_evaluated_outcome(proposal_id=prop["proposal_id"], outcome=parse_eval_json(ev_wrong), accepted=True)
        except ConflictError:
            wrong_cand_blocked = True

        # Tamper copy test in separate store
        store_t = SIMStore(tmp / "s1_tamper", public_safe=True)
        store_t.init()
        pt = store_t.propose(
            problem_name="tamper test", what="edit", files=["src/a.py"],
            predicted=["c1", "c2"], benchmark_id="b1", evaluator_id="eval.v1", candidate_ref="sha-111",
        )
        pdoc = json.loads(store_t.proposals_path.read_text(encoding="utf-8"))
        pdoc["proposals"][pt["proposal_id"]]["predicted"] = ["b1::c1"]
        store_t.proposals_path.write_text(json.dumps(pdoc), encoding="utf-8")
        tamper_blocked = False
        try:
            store_t.record_evaluated_outcome(proposal_id=pt["proposal_id"], outcome=parse_eval_json(ev_ok), accepted=True)
        except ConflictError:
            tamper_blocked = True

        res1 = store.record_evaluated_outcome(proposal_id=prop["proposal_id"], outcome=parse_eval_json(ev_ok), accepted=True)
        res2 = store.record_evaluated_outcome(proposal_id=prop["proposal_id"], outcome=parse_eval_json(ev_ok), accepted=True)
        record_check(
            "precommitment_integrity_and_idempotency",
            wrong_cand_blocked and tamper_blocked and (res1["destination"] == "ledger") and res2["idempotent"],
            {
                "wrong_candidate_blocked": wrong_cand_blocked,
                "tampered_envelope_blocked": tamper_blocked,
                "idempotent_replay": res2["idempotent"],
            },
        )

        # 2. Skysay replay regression parity (all 4 regression transitions + crash/all-skip/mismatch quarantine)
        base = {"c1": {"j": "pass"}, "c2": {"j": "fail"}, "c3": {"j": "skip"}, "c4": {"j": "fail"}, "c5": {"j": "fail"}}
        cand = {"c1": {"j": "fail"}, "c2": {"j": "skip"}, "c3": {"j": "fail"}, "c5": {"j": "pass"}}
        regs, imps = compare_replay_statuses(base, cand)
        reg_set = {(r["case"], r["was"], r["now"]) for r in regs}
        expected_regs = {("c1", "pass", "fail"), ("c2", "fail", "skip"), ("c3", "skip", "fail"), ("c4", "present", "missing")}

        crash_doc = {
            "schema": REPLAY_PACK_RESULTS_SCHEMA, "pack": "voice-pack", "manifest_sha256": "1" * 64,
            "harness_sha256": "2" * 64, "revision": "a" * 40, "app_root": "/Users/private/repo",
            "app_root_dirty": False, "call_ids": {"c1": "call_0123456789abcdef0123"},
            "cases": {"c1": [{"judge": "j", "status": "skip", "reason": "replaying_this_judge_raised"}]},
            "statuses": {"c1": {"j": "skip"}},
        }
        cp = tmp / "crash_replay.json"
        cp.write_text(json.dumps(crash_doc), encoding="utf-8")
        crash_out = parse_replay_pack_results(cp)
        record_check(
            "skysay_replay_regression_and_crash_parity",
            (reg_set == expected_regs) and (len(imps) == 1) and (not crash_out.valid),
            {"detected_regressions": len(regs), "detected_improvements": len(imps), "crash_valid": crash_out.valid},
        )

        # 3. Workflow decision replay (set, case, index) collision resistance
        wf_p = tmp / "wf.json"
        wf_p.write_text(json.dumps({
            "model": "gemini-2.5-flash", "repeats": 4,
            "rows": [
                {"set": "s", "case": "c", "index": 0, "step_id": "step_x", "kind": "turn",
                 "expected": {"route_id": "r1"}, "tally": {json.dumps({"route_id": "r1", "extra": 1}): 4}},
                {"set": "s", "case": "c", "index": 1, "step_id": "step_x", "kind": "confirmation",
                 "expected": {"confirmation": "yes"}, "tally": {json.dumps({"confirmation": "no"}): 4}},
            ],
        }), encoding="utf-8")
        wf_out = parse_workflow_decision_replay(wf_p, candidate_ref="c" * 40, corpus_sha256="d" * 64)
        record_check(
            "workflow_decision_replay_identity_and_partial_expected",
            wf_out.valid and wf_out.comparable and wf_out.passed == 1 and wf_out.failed == 1,
            {"passed": wf_out.passed, "failed": wf_out.failed, "total": wf_out.total},
        )

        # 4. Privacy boundary fuzzing (20 forbidden vectors)
        vectors = [
            "/Users/alice/secret.txt", "/home/bob/audio.wav", "/var/log/call.log", "/tmp/transcript.json",
            "/private/var/folders/x", "C:\\Users\\alice\\key.txt", "contact user@company.io",
            "dialed +14155550199", "dialed +37255512345", "call_0123456789abcdef9999",
            "CA0123456789abcdef9999", "sk-abcdefghijklmnopqrstuvwxyz1234",
            "ghp_1234567890abcdefghij1234567890", "gho_1234567890abcdefghij1234567890",
            "glpat-abcdef1234567890abcdef", "xai-abcdef1234567890abcdef",
            "AIzaSyD1234567890abcdefGHIJKLMN", "x" * 1300, "", "   ",
        ]
        blocked = 0
        for v in vectors:
            try:
                validate_public_prose(v, field="what")
            except PrivacyViolationError:
                blocked += 1
        record_check(
            "privacy_projection_fuzz_vectors",
            blocked == len(vectors),
            {"blocked": blocked, "total_vectors": len(vectors)},
        )

        # 5. Multi-process flock contention (8 workers x 15 proposals = 120 ops)
        mp_dir = tmp / "mp_store"
        SIMStore(mp_dir).init()
        procs = [multiprocessing.Process(target=_stress_worker, args=(str(mp_dir), w, 15)) for w in range(8)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=30)
        exits_ok = all(p.exitcode == 0 for p in procs)
        pdoc_mp = json.loads((mp_dir / "proposals.json").read_text(encoding="utf-8"))
        record_check(
            "multiprocess_flock_120_concurrent_transactions",
            exits_ok and len(pdoc_mp["proposals"]) == 120,
            {"all_exited_zero": exits_ok, "recorded_proposals": len(pdoc_mp["proposals"]), "expected": 120},
        )

        # 6. Deterministic legacy migration isolation (zero verified ledger pollution)
        syn_mem = tmp / "synthetic_legacy_memory"
        syn_mem.mkdir()
        (syn_mem / "MEMORY.md").write_text(
            "- [Founder no local tests](no-local-tests.md)\n"
            "- [Decoy database](decoy-db.md)\n"
            "- [Replay trap](replay-trap.md)\n",
            encoding="utf-8",
        )
        (syn_mem / "no-local-tests.md").write_text("Founder rule: never run the full test suite on laptop.\n", encoding="utf-8")
        (syn_mem / "decoy-db.md").write_text("Decoy database defaultdb is read-only archive, never use.\n", encoding="utf-8")
        (syn_mem / "replay-trap.md").write_text("Voice replay harness judge skipped when audio track missing.\n", encoding="utf-8")
        (syn_mem / "release-2026-09-01.md").write_text("Historical release outcome snapshot.\n", encoding="utf-8")

        mig_store = SIMStore(tmp / "mig_sim", public_safe=True)
        manifest = migrate_claude_memory_dir(
            syn_mem, mig_store, scope="demo", manifest_out=tmp / "mig_manifest.json", max_directives=60
        )
        footprint: dict[str, Any] = {
            "synthetic_legacy_files": manifest["total_files"],
            "sim_verified_problems_after_import": mig_store.audit()["problems_count"],
            "sim_imported_directives": manifest["counts"]["imported_directive"],
            "sim_quarantined_legacy": manifest["counts"]["quarantined_legacy"],
            "sim_archived_snapshots": manifest["counts"]["archived_snapshot"],
        }
        if legacy_memory_dir and legacy_memory_dir.is_dir():
            footprint["local_legacy_memory_files"] = sum(1 for p in legacy_memory_dir.glob("*.md") if p.is_file())
            footprint["local_legacy_memory_bytes"] = sum(p.stat().st_size for p in legacy_memory_dir.glob("*.md") if p.is_file())
        if claude_mem_db and claude_mem_db.is_file():
            footprint["local_claude_mem_db_bytes"] = claude_mem_db.stat().st_size

        record_check(
            "legacy_migration_zero_verified_pollution",
            (
                mig_store.audit()["problems_count"] == 0
                and manifest["counts"]["imported_directive"] == 2
                and manifest["counts"]["quarantined_legacy"] == 1
                and manifest["counts"]["archived_snapshot"] == 2
            ),
            footprint,
        )

    passed_all = all(c["passed"] for c in checks)
    return {
        "suite": "sim.mechanism_suite.v1",
        "passed_all": passed_all,
        "checks_passed": sum(1 for c in checks if c["passed"]),
        "checks_total": len(checks),
        "elapsed_seconds": round(time.monotonic() - t0, 3),
        "checks": checks,
    }


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Tier 1 deterministic SIM mechanism, contract & privacy suite")
    ap.add_argument("--legacy-dir", default=None, help="Optional legacy Claude memory directory to measure footprint")
    ap.add_argument("--claude-mem-db", default=None, help="Optional legacy claude-mem SQLite DB path to measure footprint")
    args = ap.parse_args()
    legacy_dir = Path(args.legacy_dir).expanduser() if args.legacy_dir else None
    claude_db = Path(args.claude_mem_db).expanduser() if args.claude_mem_db else None
    report = run_mechanism_suite(
        legacy_memory_dir=legacy_dir if (legacy_dir and legacy_dir.is_dir()) else None,
        claude_mem_db=claude_db if (claude_db and claude_db.is_file()) else None,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["passed_all"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
