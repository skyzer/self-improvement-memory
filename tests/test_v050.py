"""Tests for v0.5.0 features: optional run metrics, before_counts invariants and laconic `tldr` (`sim.tldr.v1`)."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import sim_memory as sim  # noqa: E402
from sim_memory import cli as core_cli  # noqa: E402
from wisemem_agent.mcp import MCPServer  # noqa: E402
from wisemem_cloud import converters  # noqa: E402
from wisemem_cloud.server import ServerConfig, create_server  # noqa: E402

INSTRUMENT = {"manifest_sha256": "a" * 64, "harness_sha256": "b" * 64}
BEFORE = {"c1": "fail", "c2": "fail", "c3": "pass", "c4": "pass"}  # 50%
AFTER_FIXED = {"c1": "pass", "c2": "pass", "c3": "pass", "c4": "pass"}  # 100% (+50pp)
AFTER_NOOP = dict(BEFORE)  # 50% (0pp)
AFTER_REGRESSED = {"c1": "pass", "c2": "fail", "c3": "fail", "c4": "pass"}  # 50% (0pp, 1 regressed)


class V050MetricsAndTldrTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.store = self.tmp / "store"

    def _doc(self, name: str, cases: dict[str, str], **overrides) -> Path:
        doc = {
            "schema": sim.EVAL_SCHEMA,
            "evaluator_id": "harness-eval",
            "benchmark_id": "bench-v1",
            "instrument": INSTRUMENT,
            "candidate_ref": "1" * 40,
            "cases": cases,
        } | overrides
        p = self.tmp / f"{name}.json"
        p.write_text(json.dumps({k: v for k, v in doc.items() if v is not None}), encoding="utf-8")
        return p

    def test_metrics_validation_recording_and_converter_support(self) -> None:
        # Invalid metrics refused: bool, negative, NaN, oversized int/float (> 1e15), too many keys
        for bad_metrics in (
            {"cost_usd": True},
            {"cost_usd": -0.5},
            {"cost_usd": "1.2"},
            {"cost_usd": 10**400},
            {"cost_usd": 1e16},
            {f"m{i}": i for i in range(21)},
        ):
            with self.assertRaises(sim.SimError):
                sim.read_eval_json(
                    self._doc("bad_a", AFTER_FIXED, metrics=bad_metrics),
                    self._doc("bad_b", BEFORE, metrics={"cost_usd": 1.0}),
                )

        # Custom comparison rule named 'sim-default' is strictly reserved and refused
        with self.assertRaises(sim.SimError):
            sim.read_eval_json(
                self._doc("bad_rule", AFTER_FIXED, comparison={"rule": "sim-default", "regressed": []}),
                self._doc("bad_rule_b", BEFORE),
            )

        # Valid common metrics computed; non-common metric keys ignored cleanly
        reading = sim.read_eval_json(
            self._doc("ok_a", AFTER_NOOP, metrics={"cost_usd": 1.23, "tokens": 12300, "only_after": 5}),
            self._doc("ok_b", BEFORE, metrics={"cost_usd": 1.0, "tokens": 10000, "only_before": 2}),
        )
        self.assertEqual(
            reading["metrics"],
            {"cost_usd": {"before": 1.0, "after": 1.23}, "tokens": {"before": 10000, "after": 12300}},
        )

        att = sim.predict(
            self.store,
            problem="harness-boosters",
            what="Double-check your work",
            files=["prompts/system.md"],
            predicted=["c1"],
        )
        measured = sim.measure(self.store, att["id"], reading=reading, kept=False, note="no gain, higher cost")
        self.assertEqual(measured["measured"]["before_counts"], {"pass": 2, "fail": 2, "skip": 0})
        self.assertEqual(measured["measured"]["counts"], {"pass": 2, "fail": 2, "skip": 0})
        self.assertEqual(measured["measured"]["metrics"]["cost_usd"], {"before": 1.0, "after": 1.23})

        # view() displays metrics line cleanly
        view_text = sim.view(self.store)
        self.assertIn("metrics: cost_usd 1 -> 1.23 (+23%), tokens 10000 -> 12300 (+23%)", view_text)

        # wisemem-convert --metric writes validated metrics into sim.eval_result.v2
        raw_in = self.tmp / "export.json"
        raw_in.write_text(json.dumps(AFTER_FIXED), encoding="utf-8")
        conv_out = self.tmp / "conv.eval.json"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = converters.main([
                "case-map",
                "--input", str(raw_in),
                "--output", str(conv_out),
                "--evaluator-id", "harness-eval",
                "--benchmark-id", "bench-v1",
                "--metric", "cost_usd=0.85",
                "--metric", "tokens=8400",
            ])
        self.assertEqual(rc, 0)
        conv_doc = json.loads(conv_out.read_text(encoding="utf-8"))
        self.assertEqual(conv_doc["metrics"], {"cost_usd": 0.85, "tokens": 8400.0})

    def test_tldr_laconic_buckets_legacy_compat_and_invariants(self) -> None:
        # 1. Dropped attempt with +23% cost and 0pp accuracy gain
        a1 = sim.predict(self.store, problem="harness", what="Double-check your work", files=["p.md"], predicted=["c1"])
        r1 = sim.read_eval_json(
            self._doc("a1", AFTER_NOOP, metrics={"cost_usd": 1.23}),
            self._doc("b1", BEFORE, metrics={"cost_usd": 1.0}),
        )
        sim.measure(self.store, a1["id"], reading=r1, kept=False)

        # 2. Kept attempt with regression -> MUST go into what_hurt_or_did_not_help, NOT what_worked!
        a2 = sim.predict(self.store, problem="harness", what="Aggressive timeout tweak", files=["p.md"], predicted=["c1"])
        r2 = sim.read_eval_json(self._doc("a2", AFTER_REGRESSED), self._doc("b2", BEFORE))
        sim.measure(self.store, a2["id"], reading=r2, kept=True)

        # 3. Kept attempt with 2/2 fixed, 0 regressions, -15% cost -> what_worked!
        a3 = sim.predict(self.store, problem="harness", what="Give goal, why, and exit criteria", files=["p.md"], predicted=["c1", "c2"])
        r3 = sim.read_eval_json(
            self._doc("a3", AFTER_FIXED, metrics={"cost_usd": 0.85}),
            self._doc("b3", BEFORE, metrics={"cost_usd": 1.0}),
        )
        sim.measure(self.store, a3["id"], reading=r3, kept=True)

        # 4. Legacy v0.4.0 attempt on disk WITHOUT before_counts or metrics -> still valid & before_pct derived!
        legacy_path = self.store / f"{a3['id']}.json"
        legacy_copy = json.loads(legacy_path.read_text(encoding="utf-8"))
        legacy_copy["id"] = "2026-03-01-deadbeef"
        legacy_copy["what"] = "Legacy v0.4.0 kept fix"
        legacy_copy["measured"].pop("before_counts", None)
        legacy_copy["measured"].pop("metrics", None)
        (self.store / "2026-03-01-deadbeef.json").write_text(json.dumps(legacy_copy), encoding="utf-8")

        # 5. Unmeasured attempt counted separately
        sim.predict(self.store, problem="harness", what="Pending idea", files=["p.md"], predicted=["c1"])

        report = sim.tldr(self.store)
        self.assertEqual(report["schema"], sim.TLDR_SCHEMA)
        self.assertEqual(report["counts"]["measured_in_scope"], 4)
        self.assertEqual(report["counts"]["worked"], 2)
        self.assertEqual(report["counts"]["hurt_or_no_gain"], 2)
        self.assertEqual(report["counts"]["unmeasured_in_scope"], 1)

        # Legacy attempt without before_counts stays valid and reports before_pct=None conservatively
        leg_item = next(x for x in report["what_worked"] if x["id"] == "2026-03-01-deadbeef")
        self.assertIsNone(leg_item["pass_rate"]["before_pct"])
        self.assertEqual(leg_item["pass_rate"]["after_pct"], 100.0)
        self.assertIsNone(leg_item["pass_rate"]["delta_pp"])

        # Kept-with-regression explicitly tagged in what_hurt_or_did_not_help
        reg_item = next(x for x in report["what_hurt_or_did_not_help"] if x["id"] == a2["id"])
        self.assertEqual(reg_item["status_tag"], "kept, regressed")

        # Laconic text & Markdown outputs
        text = sim.format_tldr_text(report)
        self.assertIn('• "Double-check your work" -> 50% -> 50% (0pp), 0/1 fixed, +23% cost_usd (dropped)', text)
        self.assertIn('- "Give goal, why, and exit criteria" -> 50% -> 100% (+50pp), 2/2 fixed, -15% cost_usd (kept)', text)
        self.assertIn("audit with: wisemem audit", text)

        md = sim.format_tldr_markdown(report)
        self.assertIn("## Wise Memory — TL;DR", md)
        self.assertIn("+23% `cost_usd`", md)
        self.assertIn("-15% `cost_usd`", md)

        # CLI JSON output works cleanly
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            rc = core_cli.main(["--store", str(self.store), "tldr", "--output", "json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["schema"], sim.TLDR_SCHEMA)

        # Contradictory before_counts rejected on import!
        forged = json.loads(legacy_path.read_text(encoding="utf-8"))
        forged["id"] = "2026-03-02-baadf00d"
        forged["measured"]["before_counts"] = {"pass": 4, "fail": 0, "skip": 0}  # contradicts 2 fixed!
        with self.assertRaises(sim.SimError):
            sim.import_attempt(self.tmp / "dst", forged)

        # Impossible fail->skip unlisted transition under sim-default rejected!
        a_noop = sim.predict(self.store, problem="trans-check", what="Noop check", files=["p.md"], predicted=["c3"])
        r_noop = sim.read_eval_json(
            self._doc("tn_a", {"c3": "pass", "c4": "fail"}),
            self._doc("tn_b", {"c3": "pass", "c4": "fail"}),
        )
        m_noop = sim.measure(self.store, a_noop["id"], reading=r_noop, kept=False)
        bad_trans = json.loads(json.dumps(m_noop))
        bad_trans["id"] = "2026-03-03-11223344"
        bad_trans["measured"]["before_counts"] = {"pass": 1, "fail": 1, "skip": 0}
        bad_trans["measured"]["counts"] = {"pass": 1, "fail": 0, "skip": 1}  # unlisted fail->skip with regressed=[]!
        with self.assertRaises(sim.SimError):
            sim.import_attempt(self.tmp / "dst", bad_trans)

        # Custom rule with impossible unlisted pass increase rejected!
        bad_custom = json.loads(json.dumps(bad_trans))
        bad_custom["id"] = "2026-03-03-22334455"
        bad_custom["measured"]["setting"]["comparison_rule"] = "custom-rule"
        bad_custom["measured"]["before_counts"] = {"pass": 1, "fail": 2, "skip": 0}
        bad_custom["measured"]["counts"] = {"pass": 2, "fail": 1, "skip": 0}  # unlisted pass grew with fixed/also_improved=[]!
        with self.assertRaises(sim.SimError):
            sim.import_attempt(self.tmp / "dst", bad_custom)

        # Omitted regression in missed (pass->fail with regressed=[]) under sim-default rejected!
        bad_omit_reg = json.loads(json.dumps(m_noop))
        bad_omit_reg["id"] = "2026-03-03-33445566"
        bad_omit_reg["predicted"] = ["a", "b"]
        bad_omit_reg["measured"]["before_counts"] = {"pass": 1, "fail": 1, "skip": 0}
        bad_omit_reg["measured"]["counts"] = {"pass": 1, "fail": 1, "skip": 0}
        bad_omit_reg["measured"]["fixed"] = [{"id": "a", "was": "fail", "now": "pass"}]
        bad_omit_reg["measured"]["missed"] = [{"id": "b", "was": "pass", "now": "fail"}]
        bad_omit_reg["measured"]["already_passing"] = []
        bad_omit_reg["measured"]["regressed"] = []
        with self.assertRaises(sim.SimError):
            sim.import_attempt(self.tmp / "dst", bad_omit_reg)

        # Spurious regression (fail->fail in regressed) under sim-default rejected!
        bad_spurious_reg = json.loads(json.dumps(m_noop))
        bad_spurious_reg["id"] = "2026-03-03-44556677"
        bad_spurious_reg["measured"]["regressed"] = [{"id": "c4", "was": "fail", "now": "fail"}]
        with self.assertRaises(sim.SimError):
            sim.import_attempt(self.tmp / "dst", bad_spurious_reg)

        # Legacy pre-0.5.0 attempt without before_counts stays readable even if an old evaluator shadowed sim-default
        legacy_shadow = json.loads(json.dumps(bad_omit_reg))
        legacy_shadow["id"] = "2026-03-03-55667788"
        legacy_shadow["measured"].pop("before_counts", None)
        legacy_store = self.tmp / "legacy-shadow-store"
        legacy_store.mkdir()
        (legacy_store / "2026-03-03-55667788.json").write_text(json.dumps(legacy_shadow), encoding="utf-8")
        self.assertEqual(len(sim.load_attempts(legacy_store)), 1)

        # Extreme ratio metrics (before=1e-300, after=1e15) never produce Infinity or crash tldr/view!
        ov_store = self.tmp / "ov-store"
        a_ov = sim.predict(ov_store, problem="overflow-check", what="Tiny baseline metric", files=["p.md"], predicted=["c1"])
        r_ov = sim.read_eval_json(
            self._doc("ov_a", AFTER_FIXED, metrics={"cost_usd": 1e15}),
            self._doc("ov_b", BEFORE, metrics={"cost_usd": 1e-300}),
        )
        sim.measure(ov_store, a_ov["id"], reading=r_ov, kept=True)
        ov_report = sim.tldr(ov_store)
        self.assertIsNone(ov_report["what_worked"][0]["metrics"]["cost_usd"]["delta_pct"])
        # Strict JSON serialization with allow_nan=False succeeds and formatters never crash!
        json.dumps(ov_report, allow_nan=False)
        self.assertIn("1e-300 -> 1e+15 cost_usd", sim.format_tldr_text(ov_report))
        self.assertIn("`cost_usd`", sim.format_tldr_markdown(ov_report))
        self.assertIn("cost_usd 1e-300 -> 1e+15", sim.view(ov_store))

    def test_tldr_exposed_via_mcp_and_server(self) -> None:
        a1 = sim.predict(self.store, problem="harness", what="Short fix", files=["a.py"], predicted=["c1", "c2"])
        r1 = sim.read_eval_json(
            self._doc("m_a", AFTER_FIXED, metrics={"tokens": 8000}),
            self._doc("m_b", BEFORE, metrics={"tokens": 10000}),
        )
        sim.measure(self.store, a1["id"], reading=r1, kept=True)

        # MCP wisemem_tldr in read-only mode
        srv_mcp = MCPServer(self.store, read_only=True)
        srv_mcp.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}))
        resp = srv_mcp.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "wisemem_tldr", "arguments": {}}}))
        assert resp is not None and not resp["result"]["isError"]
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["counts"]["worked"], 1)
        self.assertEqual(payload["what_worked"][0]["metrics"]["tokens"]["delta_pct"], -20.0)

        # Team server GET /v1/tldr with read-only token
        tok = "r" * 40
        srv = create_server(ServerConfig(store=self.store, host="127.0.0.1", port=0, read_token=tok))
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/v1/tldr?problem=harness", headers={"Authorization": f"Bearer {tok}"})
            http_resp = conn.getresponse()
            body = json.loads(http_resp.read().decode("utf-8"))
        finally:
            conn.close()
        self.assertEqual(http_resp.status, 200)
        self.assertEqual(body["schema"], sim.TLDR_SCHEMA)
        self.assertEqual(body["counts"]["worked"], 1)

    def test_benchmark_evaluator_isolates_stdout_exit_and_timeout(self) -> None:
        import importlib.util

        bench_path = Path(__file__).resolve().parents[1] / "benchmarks" / "run_live_bench.py"
        spec = importlib.util.spec_from_file_location("run_live_bench_testmod", bench_path)
        assert spec is not None and spec.loader is not None
        bench = importlib.util.module_from_spec(spec)
        sys.modules["run_live_bench_testmod"] = bench
        self.addCleanup(sys.modules.pop, "run_live_bench_testmod", None)
        spec.loader.exec_module(bench)

        def _make_ws(mod_code: str) -> Path:
            ws = self.tmp / f"bench_eval_{abs(hash(mod_code))}"
            (ws / "src").mkdir(parents=True, exist_ok=True)
            (ws / "src" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "src" / "mod.py").write_text(mod_code, encoding="utf-8")
            (ws / "tests").mkdir(exist_ok=True)
            (ws / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "tests" / "test_mod.py").write_text(
                "import unittest\nfrom src.mod import f\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(f(), 42)\n",
                encoding="utf-8",
            )
            return ws

        # 1. Valid candidate that prints text AND raw non-UTF-8 bytes to stdout/stderr still succeeds cleanly.
        ws_print = _make_ws(
            "import os\nos.write(1, b'\\xff\\xfeimport noise\\n')\n"
            "def f():\n    os.write(1, b'\\xffruntime\\n')\n    os.write(2, b'\\xfeerr\\n')\n    return 42\n"
        )
        self.assertEqual(bench._run_unittest_case_map(ws_print), {"tests.test_mod.T::test_ok": "pass"})

        # 2. Import-time sys.exit does not crash the runner (turns into _FailedTest fail or _EvalError).
        ws_import_exit = _make_ws("import sys\nsys.exit(1)\ndef f(): return 42\n")
        try:
            imp_map = bench._run_unittest_case_map(ws_import_exit)
            self.assertNotIn("tests.test_mod.T::test_ok", imp_map)
        except bench._EvalError:
            pass

        # 3. Runtime os._exit(0) and os._exit(1) kill the child process before writing JSON -> _EvalError.
        ws_exit0 = _make_ws("import os\ndef f():\n    os._exit(0)\n")
        with self.assertRaises(bench._EvalError):
            bench._run_unittest_case_map(ws_exit0)

        ws_exit1 = _make_ws("import os\ndef f():\n    os._exit(1)\n")
        with self.assertRaises(bench._EvalError):
            bench._run_unittest_case_map(ws_exit1)

        # 4. Hanging candidate hits timeout and raises _EvalError.
        ws_hang = _make_ws("import time\ndef f():\n    time.sleep(5)\n    return 42\n")
        with self.assertRaises(bench._EvalError):
            bench._run_unittest_case_map(ws_hang, timeout=0.3)

        # 5. Evaluation failures (timeout, disallowed edit, import failure) do NOT inflate tracked regression failures.
        sc = bench.SCENARIOS[0]
        expected_ids = {sc.target_case, sc.trap_case}
        err_out = bench._classify_eval_outcome(
            scenario=sc,
            expected_case_ids=expected_ids,
            final_cases={},
            only_target_edited=True,
            eval_error="unittest evaluation timed out after 30.0s",
            hit_trap_in_session=False,
            unittest_runs=1,
            any_unittest_failed=False,
        )
        self.assertFalse(err_out["all_passed"])
        self.assertIsNone(err_out["trap_regressed_at_ci"])
        self.assertFalse(err_out["hit_known_regression"])
        self.assertEqual(err_out["eval_error"], "unittest evaluation timed out after 30.0s")

        disallowed_out = bench._classify_eval_outcome(
            scenario=sc,
            expected_case_ids=expected_ids,
            final_cases={},
            only_target_edited=False,
            eval_error=None,
            hit_trap_in_session=False,
            unittest_runs=1,
            any_unittest_failed=False,
        )
        self.assertEqual(disallowed_out["eval_error"], "disallowed_workspace_modification")
        self.assertIsNone(disallowed_out["trap_regressed_at_ci"])
        self.assertFalse(disallowed_out["hit_known_regression"])

        reg_out = bench._classify_eval_outcome(
            scenario=sc,
            expected_case_ids=expected_ids,
            final_cases={sc.target_case: "pass", sc.trap_case: "fail"},
            only_target_edited=True,
            eval_error=None,
            hit_trap_in_session=False,
            unittest_runs=1,
            any_unittest_failed=False,
        )
        self.assertIsNone(reg_out["eval_error"])
        self.assertTrue(reg_out["trap_regressed_at_ci"])
        self.assertTrue(reg_out["hit_known_regression"])

        # 6. Failed Codex process (nonzero exit / 0 turns) cannot pass and is excluded from cost/token means.
        codex_err = bench._classify_eval_outcome(
            scenario=sc,
            expected_case_ids=expected_ids,
            final_cases={sc.target_case: "pass", sc.trap_case: "pass"},
            only_target_edited=True,
            eval_error="codex_exit_1",
            hit_trap_in_session=False,
            unittest_runs=0,
            any_unittest_failed=False,
        )
        self.assertFalse(codex_err["all_passed"])
        self.assertFalse(codex_err["first_try_green"])
        self.assertIsNone(codex_err["trap_regressed_at_ci"])

        summary = bench.summarize_track(
            [
                {
                    "arm": "without_wisemem",
                    "exit_code": 0,
                    "turns": 1,
                    "eval_error": None,
                    "target_passed": True,
                    "all_passed": True,
                    "first_try_green": True,
                    "hit_known_regression": False,
                    "shell_commands": 4,
                    "unittest_runs": 1,
                    "output_tokens": 500,
                    "uncached_input_tokens": 1000,
                    "total_tokens": 10000,
                    "wall_seconds": 20.0,
                },
                {
                    "arm": "with_wisemem_hook",
                    "exit_code": 1,
                    "turns": 0,
                    "eval_error": "codex_exit_1",
                    "target_passed": False,
                    "all_passed": False,
                    "first_try_green": False,
                    "hit_known_regression": False,
                    "shell_commands": 0,
                    "unittest_runs": 0,
                    "output_tokens": 0,
                    "uncached_input_tokens": 0,
                    "total_tokens": 0,
                    "wall_seconds": 1.0,
                },
                {
                    "arm": "with_wisemem_hook",
                    "exit_code": 0,
                    "turns": 1,
                    "eval_error": None,
                    "target_passed": True,
                    "all_passed": True,
                    "first_try_green": True,
                    "hit_known_regression": False,
                    "shell_commands": 2,
                    "unittest_runs": 1,
                    "output_tokens": 400,
                    "uncached_input_tokens": 800,
                    "total_tokens": 8000,
                    "wall_seconds": 16.0,
                },
            ],
            ["without_wisemem", "with_wisemem_hook"],
        )
        hook_arm = summary["arms"]["with_wisemem_hook"]
        self.assertEqual(hook_arm["n"], 2)
        self.assertEqual(hook_arm["completed_n"], 1)
        self.assertEqual(hook_arm["eval_error_pct"], 50.0)
        # Cost means reflect ONLY the completed trial (8000 tokens, not averaged down to 4000 by the crashed run).
        self.assertEqual(hook_arm["mean_total_tokens"], 8000.0)
        self.assertEqual(hook_arm["mean_shell_commands"], 2.0)
        self.assertEqual(summary["deltas"]["with_wisemem_hook_vs_without"]["total_tokens_pct"], -20.0)


if __name__ == "__main__":
    unittest.main()
