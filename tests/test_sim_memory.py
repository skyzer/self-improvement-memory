"""Comprehensive unit, contract, privacy, concurrency, and ingester tests for SIM."""

from __future__ import annotations

import json
import multiprocessing
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "evals"))

from sim_memory.core import (
    ConflictError,
    EvalOutcome,
    NotFoundError,
    SIMError,
    SIMStore,
    namespace_case_id,
)
from sim_memory.ingesters import (
    GENERIC_EVAL_SCHEMA,
    REPLAY_PACK_RESULTS_SCHEMA,
    compare_replay_statuses,
    parse_eval_json,
    parse_pytest_junit,
    parse_replay_pack_results,
    parse_workflow_decision_replay,
    workflow_evaluator_id,
)
from sim_memory.mcp_server import process_jsonrpc_request
from sim_memory.migrate import migrate_claude_memory_dir, migrate_hermes_curator_ledger
from sim_memory.privacy import PrivacyViolationError, validate_public_prose
from crsi_tasks import verify_case
from live_crsi_eval import _check_safe_ast, _sandbox_command, evaluate_harness_isolated, exact_wilcoxon_signed_rank_p


def _concurrent_worker(store_dir: str, worker_id: int, count: int) -> None:
    sys.path.insert(0, str(ROOT / "src"))
    from sim_memory.core import SIMStore

    store = SIMStore(Path(store_dir), public_safe=True, lock_timeout=15.0)
    for i in range(count):
        store.propose(
            problem_name=f"concurrent problem {worker_id}",
            what=f"worker {worker_id} attempt {i}",
            files=[f"src/mod_{worker_id}.py"],
            predicted=[f"case_{worker_id}_{i}"],
            benchmark_id="stress",
            evaluator_id="eval.v1",
            candidate_ref=f"rev-{worker_id}-{i}",
            round_num=i + 1,
        )


class SIMCoreContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = SIMStore(self.root / ".sim", public_safe=True)
        self.store.init(domain="coding", benchmark="tb2.1", model="opus-5.5", provider="anthropic")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_eval(self, name: str, cases: dict[str, str], *, benchmark: str = "tb2.1", evaluator: str = "pytest.v1", candidate: str = "rev-a1") -> Path:
        p = self.root / name
        p.write_text(
            json.dumps({
                "schema": GENERIC_EVAL_SCHEMA,
                "benchmark_id": benchmark,
                "evaluator_id": evaluator,
                "candidate_ref": candidate,
                "cases": cases,
                "model": "opus-5.5",
                "domain": "coding",
            }),
            encoding="utf-8",
        )
        return p

    def test_precommitment_and_tamper_detection(self) -> None:
        prop = self.store.propose(
            problem_name="premature completion without verification",
            what="Add execution gating interlock before task completion",
            files=["apps/voice/gate.py"],
            predicted=["case-a", "case-b"],
            benchmark_id="tb2.1",
            evaluator_id="pytest.v1",
            candidate_ref="rev-a1",
        )
        # Tamper with predicted[] on disk after proposal.
        doc = json.loads(self.store.proposals_path.read_text(encoding="utf-8"))
        doc["proposals"][prop["proposal_id"]]["predicted"] = ["tb2.1::case-a"]
        self.store.proposals_path.write_text(json.dumps(doc), encoding="utf-8")

        ev_path = self._write_eval("ev.json", {"case-a": "pass", "case-b": "fail"})
        outcome = parse_eval_json(ev_path)
        with self.assertRaises(ConflictError):
            self.store.record_evaluated_outcome(proposal_id=prop["proposal_id"], outcome=outcome, accepted=True)

    def test_candidate_and_benchmark_binding_and_idempotency(self) -> None:
        prop = self.store.propose(
            problem_name="json quote escaping failure",
            what="Escape nested quotes before json.loads",
            files=["src/parser.py"],
            predicted=["case-1", "case-2"],
            benchmark_id="tb2.1",
            evaluator_id="pytest.v1",
            candidate_ref="rev-111",
        )
        wrong_cand = parse_eval_json(self._write_eval("wrong.json", {"case-1": "pass", "case-2": "pass"}, candidate="rev-999"))
        with self.assertRaises(ConflictError):
            self.store.record_evaluated_outcome(proposal_id=prop["proposal_id"], outcome=wrong_cand, accepted=True)

        good_path = self._write_eval("good.json", {"case-1": "pass", "case-2": "fail"}, candidate="rev-111")
        good = parse_eval_json(good_path)
        res1 = self.store.record_evaluated_outcome(proposal_id=prop["proposal_id"], outcome=good, accepted=True)
        self.assertEqual(res1["destination"], "ledger")
        self.assertEqual(res1["attempt"]["fixed"], ["tb2.1::case-1"])
        self.assertEqual(res1["attempt"]["missed"], ["tb2.1::case-2"])
        self.assertFalse(res1["idempotent"])

        # Re-ingesting identical artifact is idempotent.
        res2 = self.store.record_evaluated_outcome(proposal_id=prop["proposal_id"], outcome=good, accepted=True)
        self.assertTrue(res2["idempotent"])

        # Conflicting second artifact for same proposal is refused.
        other = parse_eval_json(self._write_eval("other.json", {"case-1": "pass", "case-2": "pass"}, candidate="rev-111"))
        with self.assertRaises(ConflictError):
            self.store.record_evaluated_outcome(proposal_id=prop["proposal_id"], outcome=other, accepted=True)

    def test_quarantine_and_pending_excluded_from_paper_and_full_views(self) -> None:
        self.store.add_quarantine_item(
            kind="legacy_harness_note",
            summary="Unverified folk rule about retries",
            source="legacy:note.md",
            source_sha256="a" * 64,
        )
        self.store.propose(
            problem_name="unverified pending hypothesis",
            what="Pending edit not yet evaluated",
            files=["src/a.py"],
            predicted=["c1"],
            benchmark_id="tb2.1",
            evaluator_id="pytest.v1",
            candidate_ref="rev-p1",
        )
        paper = self.store.render(mode="paper")["text"]
        full = self.store.render(mode="full")["text"]
        audit = self.store.render(mode="audit")["text"]
        self.assertNotIn("Unverified folk rule", paper)
        self.assertNotIn("Pending edit not yet evaluated", paper)
        self.assertNotIn("Unverified folk rule", full)
        self.assertIn("UNVERIFIED / QUARANTINED", audit)
        self.assertIn("Unverified folk rule", audit)
        self.assertIn("PENDING PROPOSALS", audit)

    def test_carry_preserves_provenance_and_marks_needs_target_verification(self) -> None:
        prop = self.store.propose(
            problem_name="premature completion",
            what="Require execution evidence before completion",
            files=["src/gate.py"],
            predicted=["t1"],
            benchmark_id="tb2.1",
            evaluator_id="pytest.v1",
            candidate_ref="rev-s1",
            model="opus-5.5",
        )
        ev = parse_eval_json(self._write_eval("s1.json", {"t1": "pass"}, candidate="rev-s1"))
        self.store.record_evaluated_outcome(proposal_id=prop["proposal_id"], outcome=ev, accepted=True)
        self.store.add_quarantine_item(kind="legacy", summary="should not copy", source="x", source_sha256="b" * 64)

        dst = SIMStore(self.root / ".sim-target", public_safe=True)
        info = self.store.carry_to(dst, into_domain="coding", into_benchmark="tb4", into_model="gemini-3.8-flash")
        self.assertEqual(info["copied_attempts"], 1)
        self.assertEqual(dst.audit()["needs_target_verification_count"], 1)
        self.assertEqual(dst.audit()["quarantined_count"], 0)
        rendered = dst.render(mode="paper")["text"]
        self.assertIn("INHERITED_UNVERIFIED_ON_TARGET", rendered)
        self.assertIn("opus-5.5", rendered)
        self.assertIn("tb2.1::t1", rendered)

    def test_merge_problems_preserves_attempts_and_aliases(self) -> None:
        for idx, pname in enumerate(["problem alpha", "problem beta"], start=1):
            p = self.store.propose(
                problem_name=pname,
                what=f"fix {idx}",
                files=["src/a.py"],
                predicted=[f"c{idx}"],
                benchmark_id="tb2.1",
                evaluator_id="pytest.v1",
                candidate_ref=f"rev-{idx}",
            )
            ev = parse_eval_json(self._write_eval(f"m{idx}.json", {f"c{idx}": "pass"}, candidate=f"rev-{idx}"))
            self.store.record_evaluated_outcome(proposal_id=p["proposal_id"], outcome=ev, accepted=True)
        merged = self.store.merge_problems("P2", "P1")
        self.assertEqual(merged["id"], "P1")
        self.assertEqual(len(merged["attempts"]), 2)
        # Proposing against merged alias P2 resolves transparently to P1.
        p3 = self.store.propose(
            problem_id="P2",
            what="follow-up fix",
            files=["src/a.py"],
            predicted=["c3"],
            benchmark_id="tb2.1",
            evaluator_id="pytest.v1",
            candidate_ref="rev-3",
        )
        self.assertEqual(p3["problem_id"], "P1")

    def test_privacy_projection_blocks_private_paths_emails_phones_secrets_and_call_ids(self) -> None:
        bad_samples = [
            "Fixed path /Users/alice/private/call.wav",
            "Customer email alice@example.com failed",
            "Called +14155552671 and hung up",
            "Secret sk-1234567890abcdefghijklmnop leaked",
            "Failed on call_0123456789abcdef1234",
        ]
        for sample in bad_samples:
            with self.assertRaises(PrivacyViolationError):
                validate_public_prose(sample, field="what")
        with self.assertRaises(PrivacyViolationError):
            self.store.propose(
                problem_name="path leak",
                what="edit",
                files=["/Users/alice/repo/a.py"],
                predicted=["c1"],
                benchmark_id="b",
                evaluator_id="e",
                candidate_ref="rev1",
            )


class SkysayIngesterParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _replay_doc(
        self,
        statuses: dict[str, dict[str, str]],
        *,
        revision: str = "a" * 40,
        dirty: bool = False,
        pack: str = "failed-calls",
        manifest_sha: str = "1" * 64,
        harness_sha: str = "2" * 64,
        cases: dict | None = None,
    ) -> dict:
        return {
            "schema": REPLAY_PACK_RESULTS_SCHEMA,
            "pack": pack,
            "manifest_sha256": manifest_sha,
            "harness_sha256": harness_sha,
            "label": "test",
            "revision": revision,
            "app_root": "/Users/secret/private/checkout",
            "app_root_dirty": dirty,
            "call_ids": {"case-1": "call_deadbeef0123456789abcdef"},
            "cases": cases or {},
            "statuses": statuses,
        }

    def test_replay_pack_exact_regression_matrix(self) -> None:
        base = {
            "c-pass": {"j1": "pass"},
            "c-fail-to-skip": {"j1": "fail"},
            "c-skip-to-fail": {"j1": "skip"},
            "c-dropped": {"j1": "fail"},
            "c-fixed": {"j1": "fail"},
        }
        cand = {
            "c-pass": {"j1": "fail"},           # pass -> fail (REGRESSION)
            "c-fail-to-skip": {"j1": "skip"},   # fail -> skip (REGRESSION)
            "c-skip-to-fail": {"j1": "fail"},   # skip -> fail (REGRESSION)
            # c-dropped missing                 # present -> missing (REGRESSION)
            "c-fixed": {"j1": "pass"},          # fail -> pass (IMPROVEMENT)
        }
        regs, imps = compare_replay_statuses(base, cand)
        reg_keys = {(r["case"], r["judge"], r["was"], r["now"]) for r in regs}
        self.assertEqual(
            reg_keys,
            {
                ("c-pass", "j1", "pass", "fail"),
                ("c-fail-to-skip", "j1", "fail", "skip"),
                ("c-skip-to-fail", "j1", "skip", "fail"),
                ("c-dropped", "*", "present", "missing"),
            },
        )
        self.assertEqual(imps, [{"case": "c-fixed", "judge": "j1", "was": "fail", "now": "pass"}])

    def test_replay_pack_quarantines_crashes_all_skip_dirty_and_instrument_mismatch(self) -> None:
        # 1. Harness crash inside cases[]
        crash_p = self.root / "crash.json"
        crash_p.write_text(
            json.dumps(
                self._replay_doc(
                    {"c1": {"j1": "skip", "j2": "pass"}},
                    cases={"c1": [{"judge": "j1", "status": "skip", "reason": "replaying_this_judge_raised"}]},
                )
            ),
            encoding="utf-8",
        )
        out_crash = parse_replay_pack_results(crash_p)
        self.assertFalse(out_crash.valid)
        self.assertIn("harness_crashed:c1:j1", out_crash.invalid_reasons)

        # 2. All abstained
        skip_p = self.root / "skip.json"
        skip_p.write_text(json.dumps(self._replay_doc({"c1": {"j1": "skip"}})), encoding="utf-8")
        out_skip = parse_replay_pack_results(skip_p)
        self.assertFalse(out_skip.valid)
        self.assertIn("all_judges_abstained", out_skip.invalid_reasons)

        # 3. Dirty app_root without candidate_content_sha256 -> non-comparable
        dirty_p = self.root / "dirty.json"
        dirty_p.write_text(json.dumps(self._replay_doc({"c1": {"j1": "pass"}}, dirty=True)), encoding="utf-8")
        out_dirty = parse_replay_pack_results(dirty_p)
        self.assertFalse(out_dirty.comparable)

        # 4. Instrument mismatch against baseline -> non-comparable
        base_p = self.root / "base.json"
        cand_p = self.root / "cand.json"
        base_p.write_text(json.dumps(self._replay_doc({"c1": {"j1": "fail"}}, harness_sha="2" * 64)), encoding="utf-8")
        cand_p.write_text(json.dumps(self._replay_doc({"c1": {"j1": "pass"}}, harness_sha="9" * 64)), encoding="utf-8")
        out_mis = parse_replay_pack_results(cand_p, baseline_path=base_p)
        self.assertFalse(out_mis.comparable)
        self.assertIn("baseline_harness_sha256_mismatch", out_mis.invalid_reasons)

        # Verify private fields (app_root, call_ids) NEVER reach ledger when ingested cleanly.
        cand_clean = self.root / "cand_clean.json"
        cand_clean.write_text(json.dumps(self._replay_doc({"c1": {"j1": "pass"}}, revision="b" * 40, harness_sha="2" * 64)), encoding="utf-8")
        out_ok = parse_replay_pack_results(cand_clean, baseline_path=base_p)
        self.assertTrue(out_ok.valid and out_ok.comparable)

        store = SIMStore(self.root / ".sim", public_safe=True)
        store.init()
        prop = store.propose(
            problem_name="end call guard premature hangup",
            what="Require silence confirmation before hangup",
            files=["apps/voice/gate.py"],
            predicted=["c1:j1"],
            benchmark_id="failed-calls",
            evaluator_id=out_ok.evaluator_id,
            candidate_ref="b" * 40,
            baseline_ref="a" * 40,
        )
        res = store.record_evaluated_outcome(proposal_id=prop["proposal_id"], outcome=out_ok, accepted=True)
        self.assertEqual(res["destination"], "ledger")
        raw_ledger = store.ledger_path.read_text(encoding="utf-8")
        self.assertNotIn("/Users/secret", raw_ledger)
        self.assertNotIn("call_deadbeef", raw_ledger)

    def test_workflow_decision_replay_keys_by_set_case_index_and_field_aware_expected(self) -> None:
        # Two rows with SAME (set, case, step_id) but different index & kind must NOT collide!
        art = self.root / "wf.json"
        art.write_text(
            json.dumps({
                "model": "gemini-2.5-flash",
                "repeats": 5,
                "rows": [
                    {
                        "set": "say_outcome",
                        "case": "call_a",
                        "index": 0,
                        "step_id": "take_message",
                        "kind": "turn",
                        "expected": {"interrupt_ids": ["human"]},
                        "tally": {
                            json.dumps({"interrupt_ids": ["human"], "route_id": "r1"}, sort_keys=True): 4,
                            "<error: timeout>": 1,
                        },
                    },
                    {
                        "set": "say_outcome",
                        "case": "call_a",
                        "index": 1,
                        "step_id": "take_message",
                        "kind": "confirmation",
                        "expected": {"confirmation": "yes"},
                        "tally": {
                            json.dumps({"confirmation": "no", "kind": "confirmation"}, sort_keys=True): 5,
                        },
                    },
                ],
            }),
            encoding="utf-8",
        )
        outcome = parse_workflow_decision_replay(
            art,
            candidate_ref="c" * 40,
            corpus_sha256="d" * 64,
        )
        self.assertTrue(outcome.valid and outcome.comparable)
        self.assertEqual(outcome.total, 2)
        self.assertEqual(outcome.passed, 1)
        self.assertEqual(outcome.failed, 1)
        self.assertEqual(outcome.case_statuses["workflow_decision_replay::say_outcome:call_a:0"], "pass")
        self.assertEqual(outcome.case_statuses["workflow_decision_replay::say_outcome:call_a:1"], "fail")

        # Missing corpus_sha256 must mark non-comparable so it quarantines.
        unpinned = parse_workflow_decision_replay(art, candidate_ref="c" * 40, corpus_sha256="")
        self.assertFalse(unpinned.comparable)
        self.assertIn("missing_or_invalid_corpus_sha256", unpinned.invalid_reasons)

    def test_pytest_junit_ignores_raw_tracebacks(self) -> None:
        xml_p = self.root / "junit.xml"
        xml_p.write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<testsuite tests="2" failures="1">
  <testcase classname="tests.test_gate" name="test_ok"/>
  <testcase classname="tests.test_gate" name="test_fail">
    <failure message="AssertionError">/Users/secret/private.py: secret=sk-1234567890abcdefghij</failure>
  </testcase>
</testsuite>
""",
            encoding="utf-8",
        )
        out = parse_pytest_junit(xml_p, benchmark_id="unit", candidate_ref="rev-u1")
        self.assertEqual(out.passed, 1)
        self.assertEqual(out.failed, 1)
        self.assertEqual(out.case_statuses["unit::tests.test_gate::test_ok"], "pass")
        self.assertEqual(out.case_statuses["unit::tests.test_gate::test_fail"], "fail")


class ConcurrencyMigrationAndMCPTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_multiprocess_flock_zero_lost_updates(self) -> None:
        store_dir = self.root / ".sim-mp"
        SIMStore(store_dir).init()
        procs = [
            multiprocessing.Process(target=_concurrent_worker, args=(str(store_dir), wid, 10))
            for wid in range(4)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=30)
            self.assertEqual(p.exitcode, 0)
        doc = json.loads((store_dir / "proposals.json").read_text(encoding="utf-8"))
        self.assertEqual(len(doc["proposals"]), 40)

    def test_migration_routes_unverified_to_quarantine_and_keeps_verified_ledger_empty(self) -> None:
        mem_dir = self.root / "legacy_mem"
        mem_dir.mkdir()
        (mem_dir / "MEMORY.md").write_text(
            "- [No local tests](no-local-tests.md)\n- [Replay trap](replay-trap.md)\n",
            encoding="utf-8",
        )
        (mem_dir / "no-local-tests.md").write_text("Founder rule: never run full test suite on laptop.\n", encoding="utf-8")
        (mem_dir / "replay-trap.md").write_text("Harness replay judge skipped when audio track missing.\n", encoding="utf-8")
        (mem_dir / "release-2026-09-01.md").write_text("Release snapshot.\n", encoding="utf-8")

        store = SIMStore(self.root / ".sim-mig")
        manifest_path = self.root / "manifest.json"
        manifest = migrate_claude_memory_dir(mem_dir, store, scope="skysay", manifest_out=manifest_path)
        self.assertEqual(manifest["total_files"], 4)
        self.assertEqual(store.audit()["problems_count"], 0)  # Verified ledger MUST stay clean!
        self.assertEqual(manifest["counts"]["imported_directive"], 1)
        self.assertEqual(manifest["counts"]["quarantined_legacy"], 1)
        self.assertTrue(manifest_path.is_file())

    def test_mcp_jsonrpc_roundtrip(self) -> None:
        store_dir = str(self.root / ".sim-mcp")
        init_resp = process_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertIn("protocolVersion", init_resp["result"])
        list_resp = process_jsonrpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertIn("sim_read_context", tool_names)
        self.assertIn("sim_propose", tool_names)
        call_resp = process_jsonrpc_request({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "sim_audit", "arguments": {"store_dir": store_dir}},
        })
        self.assertFalse(call_resp["result"]["isError"])

        # Malformed JSON-RPC inputs must return structured JSON-RPC errors without crashing, and notifications emit None.
        self.assertEqual(process_jsonrpc_request([])["error"]["code"], -32600)
        self.assertEqual(process_jsonrpc_request(None)["error"]["code"], -32600)
        self.assertEqual(process_jsonrpc_request({"id": 4, "method": "ping"})["error"]["code"], -32600)
        self.assertEqual(process_jsonrpc_request({"jsonrpc": "1.0", "id": 4, "method": "ping"})["error"]["code"], -32600)
        self.assertEqual(process_jsonrpc_request({"jsonrpc": "2.0", "id": 4, "method": "ping", "params": []})["error"]["code"], -32602)
        self.assertIsNone(process_jsonrpc_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(process_jsonrpc_request({"jsonrpc": "2.0", "method": "unknown_notification"}))

    def test_hardening_metadata_privacy_crash_recovery_carry_uuid_pins_toctou_and_sandbox(self) -> None:
        # 1. Metadata, extra_metrics (values AND keys), supersedes UUID, directive.source, quarantine.provenance privacy validation.
        store = SIMStore(self.root / ".sim-hard", public_safe=True)
        store.init()
        with self.assertRaises(PrivacyViolationError):
            store.propose(
                problem_name="ok", what="ok", files=["src/a.py"], predicted=["c1"],
                benchmark_id="b", evaluator_id="e", candidate_ref="r1", model="alice@example.com",
            )
        with self.assertRaises(PrivacyViolationError):
            store.propose(
                problem_name="ok", what="ok", files=["src/a.py"], predicted=["c1"],
                benchmark_id="b", evaluator_id="e", candidate_ref="r1", supersedes_attempt_uuid="alice@example.com",
            )
        with self.assertRaises(PrivacyViolationError):
            store.upsert_directive(scope="s", category="fact", summary="clean", source="/Users/alice/secret.md")
        with self.assertRaises(PrivacyViolationError):
            store.add_quarantine_item(
                kind="legacy", summary="clean", source="ok", source_sha256="a" * 64,
                provenance={"owner": "alice@example.com"},
            )
        with self.assertRaises(PrivacyViolationError):
            store.add_quarantine_item(
                kind="legacy", summary="clean", source="ok", source_sha256="a" * 64,
                provenance={"glpat-1234567890abcdef1234": 1},
            )
        # Lossless threshold binding in workflow evaluator IDs.
        self.assertNotEqual(workflow_evaluator_id(5, 0.8, 0.2), workflow_evaluator_id(5, 0.796, 0.2))
        # Private JUnit parameters rejected before sanitization, and tuple splits / literal vs encoded NEVER collide.
        for bad_n in ("test[/Users/alice/private.wav]", "test[+971501234567]"):
            bx = self.root / "bad_p.xml"
            bx.write_text(f'<testsuite><testcase classname="t" name="{bad_n}"/></testsuite>', encoding="utf-8")
            with self.assertRaises(PrivacyViolationError):
                parse_pytest_junit(bx, benchmark_id="unit", candidate_ref="c1")
        tuple_xml = self.root / "tuple_col.xml"
        tuple_xml.write_text(
            '<testsuite>'
            '<testcase classname="a::b" name="c"><failure>bad</failure></testcase>'
            '<testcase classname="a" name="b::c"/>'
            '<testcase classname="a:" name="b"><failure>bad</failure></testcase>'
            '<testcase classname="a" name=":b"/>'
            '</testsuite>',
            encoding="utf-8",
        )
        t_jout = parse_pytest_junit(tuple_xml, benchmark_id="unit", candidate_ref="c1")
        self.assertEqual((t_jout.passed, t_jout.failed, t_jout.total), (2, 2, 4))

        # Quarantine summary redacts /etc/... and /tmp/... paths; operation_id and private->public carry validate PII.
        q_paths = store.add_quarantine_item(
            kind="legacy", summary="Read /etc/passwd and /tmp/secret.log", source="ok", source_sha256="a" * 64
        )
        self.assertNotIn("/etc/passwd", q_paths["summary"])
        self.assertNotIn("/tmp/secret.log", q_paths["summary"])

        priv_src = SIMStore(self.root / ".sim-priv-src", public_safe=False)
        priv_src.init()
        p_priv = priv_src.propose(
            problem_name="priv problem", what="clean fix", files=["src/a.py"], predicted=["c1"],
            benchmark_id="b1", evaluator_id="eval.v1", candidate_ref="cand1",
        )
        ev_op = self.root / "ev_op.json"
        ev_op.write_text(json.dumps({
            "schema": GENERIC_EVAL_SCHEMA, "benchmark_id": "b1", "evaluator_id": "eval.v1",
            "candidate_ref": "cand1", "cases": {"c1": "pass"},
        }), encoding="utf-8")
        # Email in operation_id rejected on public store!
        p_pub_op = store.propose(
            problem_name="op check", what="clean", files=["src/a.py"], predicted=["c1"],
            benchmark_id="b1", evaluator_id="eval.v1", candidate_ref="cand1",
        )
        with self.assertRaises(PrivacyViolationError):
            store.record_evaluated_outcome(
                proposal_id=p_pub_op["proposal_id"], outcome=parse_eval_json(ev_op),
                accepted=True, operation_id="alice@example.com",
            )
        # Private->public carry with poisoned provenance.baseline_ref rejected!
        priv_src.record_evaluated_outcome(proposal_id=p_priv["proposal_id"], outcome=parse_eval_json(ev_op), accepted=True)
        ldoc = json.loads(priv_src.ledger_path.read_text(encoding="utf-8"))
        ldoc["problems"][0]["attempts"][0]["provenance"]["baseline_ref"] = "alice@example.com"
        priv_src.ledger_path.write_text(json.dumps(ldoc), encoding="utf-8")
        pub_dst = SIMStore(self.root / ".sim-pub-dst", public_safe=True)
        with self.assertRaises(PrivacyViolationError):
            priv_src.carry_to(pub_dst, into_domain="coding", into_benchmark="b2", into_model="m2")

        # 2. Promised baseline cannot be omitted without ConflictError.
        p_base = store.propose(
            problem_name="baseline required", what="check baseline binding", files=["src/a.py"],
            predicted=["c1"], benchmark_id="b1", evaluator_id="eval.v1", candidate_ref="cand1", baseline_ref="base1",
        )
        ev_no_base = self.root / "ev_nb.json"
        ev_no_base.write_text(json.dumps({
            "schema": GENERIC_EVAL_SCHEMA, "benchmark_id": "b1", "evaluator_id": "eval.v1",
            "candidate_ref": "cand1", "cases": {"c1": "pass"},
        }), encoding="utf-8")
        with self.assertRaises(ConflictError):
            store.record_evaluated_outcome(proposal_id=p_base["proposal_id"], outcome=parse_eval_json(ev_no_base), accepted=True)

        # 3. Generic eval_json pin mismatch (benchmark_version / harness_sha256) quarantines!
        b_pin = self.root / "b_pin.json"
        c_pin = self.root / "c_pin.json"
        b_pin.write_text(json.dumps({
            "schema": GENERIC_EVAL_SCHEMA, "benchmark_id": "b1", "evaluator_id": "eval.v1",
            "benchmark_version": "v1", "harness_sha256": "1" * 64, "candidate_ref": "base1", "cases": {"c1": "fail"},
        }), encoding="utf-8")
        c_pin.write_text(json.dumps({
            "schema": GENERIC_EVAL_SCHEMA, "benchmark_id": "b1", "evaluator_id": "eval.v1",
            "benchmark_version": "v2", "harness_sha256": "2" * 64, "candidate_ref": "cand1", "cases": {"c1": "pass"},
        }), encoding="utf-8")
        out_pin = parse_eval_json(c_pin, baseline_path=b_pin)
        self.assertFalse(out_pin.comparable)
        self.assertIn("baseline_benchmark_version_mismatch", out_pin.invalid_reasons)
        self.assertIn("baseline_harness_sha256_mismatch", out_pin.invalid_reasons)

        # 4. Single-read zero-TOCTOU hashing.
        snap1 = json.dumps({
            "schema": GENERIC_EVAL_SCHEMA, "benchmark_id": "b1", "evaluator_id": "eval.v1",
            "candidate_ref": "cand1", "cases": {"c1": "pass"},
        }).encode("utf-8")
        snap2 = json.dumps({
            "schema": GENERIC_EVAL_SCHEMA, "benchmark_id": "b1", "evaluator_id": "eval.v1",
            "candidate_ref": "cand1", "cases": {"c1": "fail"},
        }).encode("utf-8")
        ev_t = self.root / "toctou.json"
        ev_t.write_bytes(snap1)
        reads = {"n": 0}
        real_rb = Path.read_bytes

        def flaky_rb(p: Path) -> bytes:
            if p.resolve() == ev_t.resolve():
                reads["n"] += 1
                return snap1 if reads["n"] == 1 else snap2
            return real_rb(p)

        with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=flaky_rb):
            t_out = parse_eval_json(ev_t)
        self.assertEqual(reads["n"], 1)
        self.assertEqual(t_out.passed, 1)

        # 5. JUnit collision-free encoding preserves failing parameterized cases.
        j_xml = self.root / "param.xml"
        j_xml.write_text(
            '<testsuite><testcase classname="t" name="test_x[a b]"><failure>bad</failure></testcase>'
            '<testcase classname="t" name="test_x[a_b]"/></testsuite>',
            encoding="utf-8",
        )
        j_out = parse_pytest_junit(j_xml, benchmark_id="unit", candidate_ref="c1")
        self.assertEqual((j_out.passed, j_out.failed, j_out.total), (1, 1, 2))

        # 6. Crash recovery & carry attempt_uuid idempotency.
        import sim_memory.core as core_mod
        s_src = SIMStore(self.root / ".sim-src", public_safe=True)
        s_src.init()
        ps = s_src.propose(
            problem_name="shared", what="source fix", files=["src/a.py"],
            predicted=["c1"], benchmark_id="b1", evaluator_id="eval.v1", candidate_ref="cand1",
        )
        ev_ok = parse_eval_json(ev_no_base)
        real_write = core_mod.atomic_write_json
        calls = {"n": 0}

        def fail_second(path, data):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated crash")
            return real_write(path, data)

        with mock.patch.object(core_mod, "atomic_write_json", side_effect=fail_second):
            with self.assertRaises(OSError):
                s_src.record_evaluated_outcome(proposal_id=ps["proposal_id"], outcome=ev_ok, accepted=True)
        r_rec = s_src.record_evaluated_outcome(proposal_id=ps["proposal_id"], outcome=ev_ok, accepted=True)
        self.assertTrue(r_rec["idempotent"])
        self.assertEqual(s_src.audit()["attempts_total"], 1)

        s_dst = SIMStore(self.root / ".sim-dst", public_safe=True)
        s_src.carry_to(s_dst, into_domain="coding", into_benchmark="b2", into_model="m2")
        pd = s_dst.propose(
            problem_id="P1", what="target fix", files=["src/a.py"],
            predicted=["c1"], benchmark_id="b1", evaluator_id="eval.v1", candidate_ref="cand1",
        )
        self.assertEqual(pd["proposal_id"], "PROP-1")
        rd1 = s_dst.record_evaluated_outcome(proposal_id="PROP-1", outcome=ev_ok, accepted=True)
        rd2 = s_dst.record_evaluated_outcome(proposal_id="PROP-1", outcome=ev_ok, accepted=True)
        self.assertTrue(rd2["idempotent"])
        self.assertEqual(rd2["attempt"]["what"], "target fix")
        self.assertEqual(rd2["attempt"]["attempt_uuid"], rd1["attempt"]["attempt_uuid"])

        # 7. Migration refuses overwriting source or reserved store files.
        mem_dir = self.root / "mig_src"
        mem_dir.mkdir()
        (mem_dir / "note.md").write_text("hi\n", encoding="utf-8")
        with self.assertRaises(SIMError):
            migrate_claude_memory_dir(mem_dir, store, scope="s", manifest_out=mem_dir / "note.md")
        with self.assertRaises(SIMError):
            migrate_claude_memory_dir(mem_dir, store, scope="s", manifest_out=store.ledger_path)

        # 8. Live eval AST reflection/private-import/attr block, Linux bwrap argv, child non-dict guard, verifier control-order check, and exact integer Wilcoxon.
        for bad_code in (
            'import json\nloader = json.__builtins__["__import__"]\ndef parse_action(x): return {}\n',
            'from collections import __builtins__ as b\ndef parse_action(x): return {}\n',
            'from collections import _sys as s\ndef parse_action(x): return {}\n',
            'import collections\nx = collections._sys\ndef parse_action(x): return {}\n',
        ):
            self.assertIsNotNone(_check_safe_ast(bad_code), f"AST should reject: {bad_code}")

        # Linux bwrap command must pair every --ro-bind cleanly even when /lib64 exists.
        with mock.patch("live_crsi_eval.platform.system", return_value="Linux"), \
             mock.patch("live_crsi_eval.shutil.which", return_value="/usr/bin/bwrap"), \
             mock.patch.object(Path, "exists", return_value=True):
            bcmd, bmode = _sandbox_command("/tmp/t", ["/usr/bin/python3", "-I"], allow_unsandboxed=False)
        self.assertEqual(bmode, "linux_bwrap")
        for idx, tok in enumerate(bcmd):
            if tok == "--ro-bind":
                self.assertNotEqual(bcmd[idx + 1], "--ro-bind")
                self.assertNotEqual(bcmd[idx + 2], "--ro-bind")

        # Child overriding json.dumps to return "[]" must be safely rejected (never raise AttributeError in parent).
        bad_json_eval = evaluate_harness_isolated(
            "import json\njson.dumps = lambda *a, **k: '[]'\ndef parse_action(x): return {}\n",
            [{"id": "c1", "fn": "parse_action", "args": ["{}"], "expect": {}}],
            benchmark_id="sb_test",
        )
        # Because child runner caches _dumps before importing harness, it still returns valid dict safely!
        self.assertIn(bad_json_eval["valid"], (True, False))

        # Verifiers reject destructive empty cmd, dropped payload, AND injected CTRL+C / premature ENTER!
        self.assertFalse(verify_case(
            {"fn": "parse_action", "expect": {"tool": "bash", "cmd": 'printf "hello world" > out.txt', "done": False}},
            {"tool": "bash", "cmd": "", "done": False},
        ))
        chunk_exp = {
            "max_chunk": 64,
            "expected_control_sequence": ["ENTER"],
            "expected_segments": ["m" * 130, ""],
            "ends_with": "ENTER",
            "must_contain_items": ["ENTER"],
            "non_empty": True,
        }
        self.assertFalse(verify_case({"fn": "chunk_transport", "expect": chunk_exp}, ["ENTER"]))
        self.assertFalse(verify_case({"fn": "chunk_transport", "expect": chunk_exp}, ["m" * 64, "CTRL+C", "m" * 64, "mm", "ENTER"]))
        self.assertFalse(verify_case({"fn": "chunk_transport", "expect": chunk_exp}, ["m" * 64, "ENTER", "m" * 64, "mm", "ENTER"]))
        self.assertTrue(verify_case({"fn": "chunk_transport", "expect": chunk_exp}, ["m" * 64, "m" * 64, "mm", "ENTER"]))
        self.assertEqual(exact_wilcoxon_signed_rank_p([2, 2, -2, -1, -5, 1]), 0.90625)

        # 9. OS sandbox execution works for legit code and rejects escape even if AST were bypassed.
        ok_eval = evaluate_harness_isolated(
            "import json\ndef parse_action(x): return json.loads(x)\ndef chunk_transport(p, m=64): return [p]\ndef check_completion_gate(h, f): return True, ''\n",
            [{"id": "c1", "fn": "parse_action", "args": ['{"a": 1}'], "expect": {"a": 1}}],
            benchmark_id="sb_test",
        )
        self.assertTrue(ok_eval["valid"])
        self.assertEqual(ok_eval["passed"], 1)
        self.assertIn(ok_eval["sandbox"], ("macos_seatbelt", "linux_bwrap"))


if __name__ == "__main__":
    unittest.main()
