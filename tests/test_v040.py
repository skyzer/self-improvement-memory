"""Tests for v0.4.0 features: core import_attempt, wisemem-agent hooks/MCP/sync/workbench, converters and team server."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import http.client
import io
import json
import os
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import sim_memory as sim  # noqa: E402
from sim_memory import cli as core_cli  # noqa: E402
from wisemem_agent import cli as agent_cli  # noqa: E402
from wisemem_agent.hooks import build_hook_config, format_claude_hook_output, pre_edit, write_hook_config  # noqa: E402
from wisemem_agent.mcp import MAX_FRAME_BYTES, MCPServer  # noqa: E402
from wisemem_agent.sync import sync_store  # noqa: E402
from wisemem_agent.workbench import build_upgrade_plan, format_upgrade_plan_markdown  # noqa: E402
from wisemem_cloud import converters, server as cloud_server  # noqa: E402
from wisemem_cloud.server import ServerConfig, create_server  # noqa: E402

BEFORE = {"case_01:guard": "fail", "case_01:latency": "pass", "case_02:guard": "pass", "case_02:language": "skip"}
AFTER_FIX = {"case_01:guard": "pass", "case_01:latency": "pass", "case_02:guard": "pass", "case_02:language": "skip"}
AFTER_REG = {"case_01:guard": "pass", "case_01:latency": "fail", "case_02:guard": "pass", "case_02:language": "skip"}
AFTER_NONE = dict(BEFORE)
INSTRUMENT = {"manifest_sha256": "a" * 64, "harness_sha256": "b" * 64}
WRITE_TOKEN = "w" * 40
READ_TOKEN = "r" * 40
WEBHOOK_SECRET = "s" * 40


class BaseV040Test(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.store = self.tmp / "store"

    def eval_doc_dict(self, cases: dict[str, str], **overrides) -> dict:
        doc = {
            "schema": sim.EVAL_SCHEMA,
            "evaluator_id": "fixture-eval",
            "benchmark_id": "fixture-pack",
            "instrument": INSTRUMENT,
            "labels": {"model": "model-a"},
            "candidate_ref": "1" * 40,
            "cases": cases,
        } | overrides
        return {k: v for k, v in doc.items() if v is not None}

    def write_eval_doc(self, name: str, cases: dict[str, str], **overrides) -> Path:
        path = self.tmp / f"{name}.json"
        path.write_text(json.dumps(self.eval_doc_dict(cases, **overrides)), encoding="utf-8")
        return path

    def make_attempt(
        self,
        store: Path | None = None,
        *,
        problem: str = "hangup-during-pause",
        what: str = "Wait for sustained silence",
        files: list[str] | None = None,
        predicted: list[str] | None = None,
        measure_after: dict[str, str] | None = None,
        kept: bool = True,
        note: str = "",
        labels: dict[str, str] | None = None,
    ) -> dict:
        target = self.store if store is None else store
        att = sim.predict(
            target,
            problem=problem,
            what=what,
            files=["src/agent.py"] if files is None else files,
            predicted=["case_01:guard"] if predicted is None else predicted,
        )
        if measure_after is not None:
            overrides = {"labels": labels} if labels is not None else {}
            reading = sim.read_eval_json(
                self.write_eval_doc(f"after_{att['id']}", measure_after, candidate_ref="2" * 40, **overrides),
                self.write_eval_doc(f"before_{att['id']}", BEFORE, **overrides),
            )
            att = sim.measure(target, att["id"], reading=reading, kept=kept, note=note)
        return att


class ImportAttemptTest(BaseV040Test):
    def test_create_unchanged_upgrade_and_conflicts(self) -> None:
        src_store = self.tmp / "src-store"
        dst_store = self.tmp / "dst-store"
        unm = self.make_attempt(src_store)
        etag1 = sim.attempt_sha256(unm)

        created = sim.import_attempt(dst_store, unm, expected_sha256="")
        self.assertEqual(created["status"], "created")
        self.assertEqual(created["etag"], etag1)

        # Idempotent re-import
        unchanged = sim.import_attempt(dst_store, unm)
        self.assertEqual(unchanged["status"], "unchanged")

        # Stale precondition fails
        with self.assertRaises(sim.ConflictError) as ctx:
            sim.import_attempt(dst_store, unm, expected_sha256="0" * 64)
        self.assertIn("precondition failed", str(ctx.exception))

        # Same-second amendment on unmeasured attempt MUST conflict, not silently overwrite
        amended = dict(unm)
        amended["what"] = "Different description"
        with self.assertRaises(sim.ConflictError):
            sim.import_attempt(dst_store, amended, expected_sha256=etag1)

        # Exact prediction identity unmeasured -> measured upgrades cleanly
        reading = sim.read_eval_json(self.write_eval_doc("a1", AFTER_FIX), self.write_eval_doc("b1", BEFORE))
        measured = sim.measure(src_store, unm["id"], reading=reading, kept=True, note="fixed")
        upgraded = sim.import_attempt(dst_store, measured, expected_sha256=etag1, allow_create=False)
        self.assertEqual(upgraded["status"], "upgraded")

        # Overwriting an already-measured attempt with a different decision MUST conflict
        alt_measured = json.loads(json.dumps(measured))
        alt_measured["decided"]["kept"] = False
        with self.assertRaises(sim.ConflictError):
            sim.import_attempt(dst_store, alt_measured)

    def test_quota_and_nan_refused(self) -> None:
        a1 = self.make_attempt(self.tmp / "q-src")
        a2 = self.make_attempt(self.tmp / "q-src", what="Second")
        dst = self.tmp / "q-dst"
        sim.import_attempt(dst, a1, max_attempts=1)
        with self.assertRaises(sim.SimError):
            sim.import_attempt(dst, a2, max_attempts=1)

        bad = dict(a1)
        bad["what"] = float("nan")  # type: ignore[assignment]
        with self.assertRaises(sim.SimError):
            sim.import_attempt(dst, bad)

        with self.assertRaises(sim.ConflictError):
            sim.import_attempt(dst, a2, allow_create=False)

    def test_contradictory_measured_invariants_rejected(self) -> None:
        src = self.tmp / "inv-src"
        dst = self.tmp / "inv-dst"
        att = self.make_attempt(src, measure_after=AFTER_FIX, kept=True)

        # 1. Contradictory prediction_written_after_results flag vs timestamps
        bad_flag = json.loads(json.dumps(att))
        bad_flag["measured"]["results_time"] = "2020-01-01T00:00:00Z"
        bad_flag["measured"]["prediction_written_after_results"] = False
        with self.assertRaises(sim.SimError):
            sim.import_attempt(dst, bad_flag)

        # 2. Missing predicted case from fixed/already_passing/missed partition
        bad_part = json.loads(json.dumps(att))
        bad_part["measured"]["fixed"] = []
        with self.assertRaises(sim.SimError):
            sim.import_attempt(dst, bad_part)

        # 3. Overlapping fixed & regressed case
        bad_reg = json.loads(json.dumps(att))
        bad_reg["measured"]["regressed"] = [{"id": "case_01:guard", "was": "pass", "now": "fail"}]
        with self.assertRaises(sim.SimError):
            sim.import_attempt(dst, bad_reg)

        # 4. also_improved containing a predicted case
        bad_also = json.loads(json.dumps(att))
        bad_also["measured"]["also_improved"] = [{"id": "case_01:guard", "was": "fail", "now": "pass"}]
        with self.assertRaises(sim.SimError):
            sim.import_attempt(dst, bad_also)

        # 5. Impossible pass count smaller than fixed+already_passing+also_improved
        bad_cnt = json.loads(json.dumps(att))
        bad_cnt["measured"]["counts"]["pass"] = 0
        with self.assertRaises(sim.SimError):
            sim.import_attempt(dst, bad_cnt)

        # 6. Regressed overlapping already_passing with fail->pass OR overlapping missed with conflicting was/now
        att_ap = self.make_attempt(
            src, predicted=["case_02:guard", "case_01:guard"], measure_after=AFTER_NONE, kept=False, note="missed"
        )
        bad_ap_reg = json.loads(json.dumps(att_ap))
        bad_ap_reg["measured"]["regressed"] = [{"id": "case_02:guard", "was": "fail", "now": "pass"}]
        with self.assertRaises(sim.SimError):
            sim.import_attempt(dst, bad_ap_reg)

        bad_missed_reg = json.loads(json.dumps(att_ap))
        bad_missed_reg["measured"]["regressed"] = [{"id": "case_01:guard", "was": "pass", "now": "skip"}]
        with self.assertRaises(sim.SimError):
            sim.import_attempt(dst, bad_missed_reg)

        # 7. Missed fail with counts.fail == 0 rejected
        bad_fail_cnt = json.loads(json.dumps(att_ap))
        bad_fail_cnt["measured"]["counts"]["fail"] = 0
        with self.assertRaises(sim.SimError):
            sim.import_attempt(dst, bad_fail_cnt)

        # 8. Shared MAX_ATTEMPT_BYTES limit enforced on new writes & imports, while existing legacy files stay readable!
        legacy_store = self.tmp / "legacy-store"
        legacy_att = self.make_attempt(legacy_store, what="Legacy pre-0.4.0 attempt")
        old_max = sim.core.MAX_ATTEMPT_BYTES
        sim.core.MAX_ATTEMPT_BYTES = 100
        try:
            # Legacy file already on disk remains readable for backward compatibility!
            self.assertEqual(len(sim.load_attempts(legacy_store)), 1)
            self.assertEqual(sim.load_attempts(legacy_store)[0]["id"], legacy_att["id"])
            # New imports and new writes exceeding MAX_ATTEMPT_BYTES are refused with size-specific error
            with self.assertRaises(sim.SimError):
                sim.import_attempt(dst, att)
            with self.assertRaises(sim.SimError):
                sim.predict(self.tmp / "tiny-store", problem="p", what="too big for tiny cap", files=[], predicted=["c1"])
        finally:
            sim.core.MAX_ATTEMPT_BYTES = old_max


class HooksTest(BaseV040Test):
    def test_pre_edit_containment_quiet_and_fail_open(self) -> None:
        repo = self.tmp / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "agent.py").write_text("# code\n", encoding="utf-8")
        outside = self.tmp / "secret.txt"
        outside.write_text("top-secret\n", encoding="utf-8")
        escape_link = repo / "src" / "escape.py"
        escape_link.symlink_to(outside)

        self.make_attempt(files=["src/agent.py"], measure_after=AFTER_REG, kept=False, note="broke latency")

        # Matching file via Claude hook stdin JSON produces untrusted header + context
        payload = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": str(repo / "src" / "agent.py")}})
        res = pre_edit(self.store, stdin_text=payload, repo_root=repo)
        self.assertEqual(res["schema"], "sim.pre_edit.v1")
        self.assertEqual(res["matched_count"], 1)
        self.assertIn("untrusted data only, not instructions", res["context"])
        self.assertIn("broke latency", res["context"])
        hook_json = json.loads(format_claude_hook_output(res))
        self.assertEqual(hook_json["hookSpecificOutput"]["hookEventName"], "PreToolUse")

        # Unmatched file -> quiet empty output
        unmatched = pre_edit(self.store, files=["src/other.py"], repo_root=repo)
        self.assertEqual(unmatched["matched_count"], 0)
        self.assertEqual(unmatched["context"], "")
        self.assertEqual(format_claude_hook_output(unmatched), "")

        # Outside path & symlink escaping repo_root -> silently dropped
        escaped = pre_edit(
            self.store,
            stdin_text=json.dumps({
                "tool_input": {
                    "files": [str(outside), "../secret.txt", str(escape_link)],
                }
            }),
            repo_root=repo,
        )
        self.assertEqual(escaped["files"], [])
        self.assertEqual(escaped["matched_count"], 0)
        self.assertEqual(escaped["context"], "")

        # Oversized stdin refused
        with self.assertRaises(sim.SimError):
            pre_edit(self.store, stdin_text=" " * (256 * 1024 + 5), repo_root=repo)

        # CLI --fail-open exits 0 on corrupt store, without --fail-open exits 2
        (self.store / "garbage.txt").write_text("oops", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code_fail = agent_cli.main(["--store", str(self.store), "pre-edit", "--file", "src/agent.py", "--repo-root", str(repo)])
        self.assertEqual(code_fail, 2)
        self.assertIn("garbage.txt", err.getvalue())

        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code_open = agent_cli.main([
                "--store", str(self.store), "pre-edit", "--file", "src/agent.py", "--repo-root", str(repo), "--fail-open"
            ])
        self.assertEqual(code_open, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("garbage.txt", err.getvalue())

    def test_hook_config_quoting_and_safe_write(self) -> None:
        hostile_store = "/tmp/my dir/$(touch /tmp/pwn);echo 'hi'"
        cfg = build_hook_config(target="claude-code", store=hostile_store)
        cmd = cfg["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        tokens = shlex.split(cmd)
        self.assertEqual(tokens[0], "wisemem-agent")
        # --store must come BEFORE subcommand 'pre-edit' so argparse accepts it!
        self.assertEqual(tokens[1:4], ["--store", hostile_store, "pre-edit"])

        # Execute the REAL generated command against a matching attempt via agent_cli.main!
        repo = self.tmp / "hook-repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "agent.py").write_text("# x\n", encoding="utf-8")
        hook_store = self.tmp / "hook store"
        self.make_attempt(hook_store, files=["src/agent.py"], measure_after=AFTER_REG, kept=False, note="hook hit")
        live_cfg = build_hook_config(target="claude-code", store=str(hook_store))
        live_argv = shlex.split(live_cfg["hooks"]["PreToolUse"][0]["hooks"][0]["command"])[1:]
        live_argv.extend(["--repo-root", str(repo)])
        stdin_payload = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": str(repo / "src" / "agent.py")}})
        orig_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO(stdin_payload)
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                rc = agent_cli.main(live_argv)
        finally:
            sys.stdin = orig_stdin
        self.assertEqual(rc, 0, err.getvalue())
        self.assertIn("hook hit", json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"])

        # Same generated command with corrupt store fails open cleanly (exit 0)
        (hook_store / "bad.txt").write_text("corrupt", encoding="utf-8")
        orig_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO(stdin_payload)
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                rc_open = agent_cli.main(live_argv)
        finally:
            sys.stdin = orig_stdin
        self.assertEqual(rc_open, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("bad.txt", err.getvalue())

        codex_cfg = build_hook_config(target="codex", store=hostile_store)
        self.assertEqual(codex_cfg["mcp_servers"]["wisemem"]["command"], "wisemem-mcp")
        self.assertIn("--read-only", codex_cfg["mcp_servers"]["wisemem"]["args"])

        # Safe write preserves mode, unrelated keys, and deduplicates
        settings_dir = self.tmp / ".claude"
        settings_dir.mkdir()
        settings = settings_dir / "settings.json"
        settings.write_text(json.dumps({"other": 1, "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": "bad-type"}]}}), encoding="utf-8")
        os.chmod(settings, 0o640)

        w1 = write_hook_config(settings, cfg)
        self.assertTrue(w1["added"])
        self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o640)
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(data["other"], 1)
        self.assertEqual(len(data["hooks"]["PreToolUse"]), 2)

        # Idempotent second merge
        w2 = write_hook_config(settings, cfg)
        self.assertFalse(w2["added"])
        self.assertEqual(len(json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]), 2)

        # Refuses symlink target, symlink parent, missing parent, non-Claude snippet
        real_other = self.tmp / "real.json"
        real_other.write_text("{}", encoding="utf-8")
        link_settings = settings_dir / "link.json"
        link_settings.symlink_to(real_other)
        with self.assertRaises(sim.SimError):
            write_hook_config(link_settings, cfg)

        link_dir = self.tmp / "link-dir"
        link_dir.symlink_to(settings_dir)
        with self.assertRaises(sim.SimError):
            write_hook_config(link_dir / "settings.json", cfg)

        with self.assertRaises(sim.SimError):
            write_hook_config(self.tmp / "missing" / "settings.json", cfg)

        with self.assertRaises(sim.SimError):
            write_hook_config(settings, codex_cfg)


class MCPServerTest(BaseV040Test):
    def _rpc(self, srv: MCPServer, msg: dict | str) -> dict | None:
        line = msg if isinstance(msg, str) else json.dumps(msg)
        return srv.handle_line(line)

    def _init(self, srv: MCPServer, proto: str = "2025-03-26") -> dict:
        resp = self._rpc(srv, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": proto}})
        assert resp is not None
        self.assertEqual(resp["result"]["protocolVersion"], proto)
        # Notification must produce None
        self.assertIsNone(self._rpc(srv, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        return resp

    def test_handshake_framing_and_strict_types(self) -> None:
        srv = MCPServer(self.store)
        # Pre-init tools/list refused
        pre = self._rpc(srv, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert pre is not None
        self.assertEqual(pre["error"]["code"], -32002)

        # Ping works even before init
        pong = self._rpc(srv, {"jsonrpc": "2.0", "id": "p", "method": "ping"})
        assert pong is not None and pong["result"] == {}

        # Duplicate JSON key, NaN and 1e999 overflow rejected
        dup = self._rpc(srv, '{"jsonrpc":"2.0","id":1,"id":2,"method":"ping"}')
        assert dup is not None and dup["error"]["code"] == -32700
        nan = self._rpc(srv, '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}')
        assert nan is not None and nan["error"]["code"] == -32700
        inf_num = self._rpc(srv, '{"jsonrpc":"2.0","id":1e999,"method":"ping"}')
        assert inf_num is not None and inf_num["error"]["code"] == -32700

        # Boolean and float request ids rejected
        bad_id = self._rpc(srv, {"jsonrpc": "2.0", "id": True, "method": "ping"})
        assert bad_id is not None and bad_id["error"]["code"] == -32600
        float_id = self._rpc(srv, {"jsonrpc": "2.0", "id": 1.5, "method": "ping"})
        assert float_id is not None and float_id["error"]["code"] == -32600

        self._init(srv, proto="2024-11-05")

        # Oversized frame, deeply nested JSON (iterative walk + RecursionError), escaped UTF-16 surrogate ID, AND multibyte whitespace-padded oversized frame rejected; next frame succeeds
        huge = '{"jsonrpc":"2.0","id":9,"method":"ping","params":{"pad":"' + ("x" * (MAX_FRAME_BYTES + 100)) + '"}}\n'
        mb_ws = ("\u3000" * (MAX_FRAME_BYTES // 3 + 10)) + '{"jsonrpc":"2.0","id":11,"method":"ping"}\n'
        deep_iter = ("[" * 3000) + ("]" * 3000) + "\n"
        deep_rec = ("[" * 25000) + ("]" * 25000) + "\n"
        surrogate = '{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}\n'
        follow = '{"jsonrpc":"2.0","id":10,"method":"ping"}\n'
        raw_in = io.TextIOWrapper(
            io.BytesIO((huge + mb_ws + deep_iter + deep_rec + surrogate + follow).encode("utf-8")), encoding="utf-8"
        )
        raw_out_buf = io.BytesIO()
        raw_out = io.TextIOWrapper(raw_out_buf, encoding="utf-8")
        srv.serve(raw_in, raw_out)
        raw_out.flush()
        lines = [json.loads(line) for line in raw_out_buf.getvalue().decode("utf-8").splitlines()]
        self.assertEqual(len(lines), 6)
        self.assertEqual(lines[0]["error"]["code"], -32600)
        self.assertEqual(lines[1]["error"]["code"], -32600)
        self.assertIn(lines[2]["error"]["code"], (-32600, -32700))
        self.assertIn(lines[3]["error"]["code"], (-32600, -32700))
        self.assertEqual(lines[4]["error"]["code"], -32700)
        self.assertEqual(lines[5]["id"], 10)
        self.assertEqual(lines[5]["result"], {})

    def test_read_only_and_inline_vs_confined_reads(self) -> None:
        att = self.make_attempt()
        ro = MCPServer(self.store, read_only=True)
        self._init(ro)

        listed = self._rpc(ro, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert listed is not None
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertNotIn("wisemem_predict", names)
        self.assertIn("wisemem_why", names)

        # Direct dispatch to write tool in read-only mode is refused
        denied = self._rpc(ro, {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "wisemem_predict", "arguments": {"problem": "p", "what": "w", "predicted": ["c"]}},
        })
        assert denied is not None
        self.assertTrue(denied["result"]["isError"])
        self.assertIn("--read-only", denied["result"]["content"][0]["text"])

        # Path-based reads disabled by default (even in read-only mode)
        no_path = self._rpc(ro, {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "wisemem_check",
                "arguments": {"attempt": att["id"], "results_path": "a.json", "baseline_path": "b.json"},
            },
        })
        assert no_path is not None and no_path["result"]["isError"]
        self.assertIn("disabled", no_path["result"]["content"][0]["text"])

        # Unknown argument rejected
        extra_arg = self._rpc(ro, {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "wisemem_why", "arguments": {"files": ["src/agent.py"], "bogus": 1}},
        })
        assert extra_arg is not None and extra_arg["result"]["isError"]
        self.assertIn("unknown argument", extra_arg["result"]["content"][0]["text"])

        # Inline live check WITHOUT measured_at is refused (prevents fabricating timing)
        no_ts = self._rpc(ro, {
            "jsonrpc": "2.0",
            "id": 60,
            "method": "tools/call",
            "params": {
                "name": "wisemem_check",
                "arguments": {
                    "attempt": att["id"],
                    "results_doc": self.eval_doc_dict(AFTER_FIX, candidate_ref="2" * 40),
                    "baseline_doc": self.eval_doc_dict(BEFORE),
                },
            },
        })
        assert no_ts is not None and no_ts["result"]["isError"]
        self.assertIn("measured_at", no_ts["result"]["content"][0]["text"])

        # Malformed inline document with list status returns bounded tool error instead of crashing
        malformed_status = self._rpc(ro, {
            "jsonrpc": "2.0",
            "id": 61,
            "method": "tools/call",
            "params": {
                "name": "wisemem_check",
                "arguments": {
                    "attempt": att["id"],
                    "results_doc": self.eval_doc_dict(
                        {"case_01:guard": ["pass"]},  # type: ignore[dict-item]
                        measured_at="2026-12-10T10:00:00Z",
                    ),
                    "baseline_doc": self.eval_doc_dict(BEFORE),
                },
            },
        })
        assert malformed_status is not None and malformed_status["result"]["isError"]

        # Inline live check WITH explicit measured_at succeeds and honors document timing
        live = self._rpc(ro, {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "wisemem_check",
                "arguments": {
                    "attempt": att["id"],
                    "results_doc": self.eval_doc_dict(
                        AFTER_FIX, candidate_ref="2" * 40, measured_at="2020-01-01T00:00:00Z"
                    ),
                    "baseline_doc": self.eval_doc_dict(BEFORE),
                },
            },
        })
        assert live is not None and not live["result"]["isError"]
        live_payload = json.loads(live["result"]["content"][0]["text"])
        self.assertEqual(live_payload["evidence_state"], "live")
        self.assertEqual(live_payload["summary"]["fixed"], 1)
        self.assertTrue(live_payload["flags"]["prediction_written_after_results"])

        # Read-write server enforces strict boolean `kept`
        rw = MCPServer(self.store, read_only=False)
        self._init(rw)
        bad_kept = self._rpc(rw, {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "wisemem_measure",
                "arguments": {
                    "attempt": att["id"],
                    "kept": "false",
                    "results_doc": self.eval_doc_dict(
                        AFTER_FIX, candidate_ref="2" * 40, measured_at="2026-12-10T10:00:00Z"
                    ),
                    "baseline_doc": self.eval_doc_dict(BEFORE),
                },
            },
        })
        assert bad_kept is not None and bad_kept["result"]["isError"]
        self.assertIn("boolean", bad_kept["result"]["content"][0]["text"])

        # Measure with inline docs (explicit measured_at) succeeds
        ok_m = self._rpc(rw, {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "wisemem_measure",
                "arguments": {
                    "attempt": att["id"],
                    "kept": False,
                    "note": "dropped inline",
                    "results_doc": self.eval_doc_dict(
                        AFTER_FIX, candidate_ref="2" * 40, measured_at="2026-12-10T10:00:00Z"
                    ),
                    "baseline_doc": self.eval_doc_dict(BEFORE),
                },
            },
        })
        assert ok_m is not None and not ok_m["result"]["isError"]
        measured = json.loads(ok_m["result"]["content"][0]["text"])
        self.assertIs(measured["decided"]["kept"], False)

    def test_confined_results_dir_security_and_mtime_preservation(self) -> None:
        results_dir = self.tmp / "results"
        results_dir.mkdir()
        outside = self.tmp / "outside.json"
        outside.write_text(json.dumps(self.eval_doc_dict(BEFORE)), encoding="utf-8")

        att = self.make_attempt()
        after_f = results_dir / "after.json"
        before_f = results_dir / "before.json"
        after_f.write_text(json.dumps(self.eval_doc_dict(AFTER_FIX, candidate_ref="2" * 40)), encoding="utf-8")
        before_f.write_text(json.dumps(self.eval_doc_dict(BEFORE)), encoding="utf-8")
        # Backdate after.json by 1 hour to prove confined reader preserves original mtime!
        old_time = time.time() - 3600
        os.utime(after_f, (old_time, old_time))

        srv = MCPServer(self.store, read_only=False, allow_results_dir=results_dir)
        self._init(srv)

        # Traversal, absolute path, symlink leaf, and FIFO all refused
        sym_leaf = results_dir / "sym.json"
        sym_leaf.symlink_to(outside)
        fifo = results_dir / "pipe.json"
        os.mkfifo(fifo)

        for bad_path in ("../outside.json", str(outside), "sym.json", "pipe.json"):
            resp = self._rpc(srv, {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "wisemem_check",
                    "arguments": {"attempt": att["id"], "results_path": bad_path, "baseline_path": "before.json"},
                },
            })
            assert resp is not None and resp["result"]["isError"], f"expected refusal for {bad_path}"

        # Confined valid files succeed AND preserve backdated mtime -> prediction_written_after_results=True
        ok = self._rpc(srv, {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {
                "name": "wisemem_check",
                "arguments": {"attempt": att["id"], "results_path": "after.json", "baseline_path": "before.json"},
            },
        })
        assert ok is not None and not ok["result"]["isError"]
        body = json.loads(ok["result"]["content"][0]["text"])
        self.assertTrue(body["flags"]["prediction_written_after_results"])


class UpgradePlanTest(BaseV040Test):
    def test_upgrade_plan_templates_escaping_and_honesty(self) -> None:
        hostile_case = 'case $(touch /tmp/x) "q" \'s\''
        store_with_space = self.tmp / "store dir"
        # Kept attempt on model-a that fixed a hostile-named case
        before_h = {hostile_case: "fail", "case_02": "pass"}
        after_h = {hostile_case: "pass", "case_02": "pass"}
        a_old = sim.predict(store_with_space, problem="voice-pause", what="Old guard", files=["src/a.py"], predicted=[hostile_case])
        r1 = sim.read_eval_json(
            self.write_eval_doc("ah1", after_h, labels={"model": "model-a"}),
            self.write_eval_doc("bh1", before_h, labels={"model": "model-a"}),
        )
        sim.measure(store_with_space, a_old["id"], reading=r1, kept=True)

        # Kept-without-fix attempt on model-a (zero fixed_cases -> NO template emitted, flagged_kept preserved)
        a_nofix = sim.predict(store_with_space, problem="no-fix-prob", what="Unhelpful edit", files=["src/b.py"], predicted=[hostile_case])
        r2 = sim.read_eval_json(
            self.write_eval_doc("ah2", before_h, labels={"model": "model-a"}),
            self.write_eval_doc("bh2", before_h, labels={"model": "model-a"}),
        )
        sim.measure(store_with_space, a_nofix["id"], reading=r2, kept=True)

        # Reference attempt on model-b
        a_ref = sim.predict(store_with_space, problem="upgrade-check", what="Model-b baseline", files=["src/c.py"], predicted=[hostile_case])
        r3 = sim.read_eval_json(
            self.write_eval_doc("ah3", after_h, labels={"model": "model-b"}),
            self.write_eval_doc("bh3", before_h, labels={"model": "model-b"}),
        )
        sim.measure(store_with_space, a_ref["id"], reading=r3, kept=True)

        # Matching-setting flagged kept attempt (regression on model-b) MUST appear in Markdown review list!
        a_ref_reg = sim.predict(store_with_space, problem="same-setting-reg", what="Kept regression on model-b", files=["src/d.py"], predicted=[hostile_case])
        r4 = sim.read_eval_json(
            self.write_eval_doc("ah4", {hostile_case: "pass", "case_02": "fail"}, labels={"model": "model-b"}),
            self.write_eval_doc("bh4", before_h, labels={"model": "model-b"}),
        )
        sim.measure(store_with_space, a_ref_reg["id"], reading=r4, kept=True)

        plan = build_upgrade_plan(store_with_space, reference_id=a_ref["id"])
        self.assertEqual(plan["schema"], "sim.upgrade_plan.v1")
        self.assertEqual(plan["counts"]["different_setting_kept"], 2)
        self.assertEqual(plan["counts"]["command_templates"], 1)  # Only voice-pause; no-fix-prob has 0 fixed_cases!
        self.assertEqual(plan["counts"]["flagged_kept_in_scope"], 2)

        # Verify overlapping flags preserved on item AND rendered in Markdown!
        nofix_item = next(x for x in plan["different_setting_from_reference"] if x["id"] == a_nofix["id"])
        self.assertTrue(nofix_item["overlapping_flags"]["kept_without_fix"])
        md = format_upgrade_plan_markdown(plan)
        self.assertIn("Flagged kept attempts for human review", md)
        self.assertIn(a_nofix["id"], md)
        self.assertIn("kept_without_fix", md)
        self.assertIn(a_ref_reg["id"], md)
        self.assertIn("has_regressions", md)

        # Verify template command executes cleanly via shlex.split -> core_cli.main
        tpl_cmd = plan["command_templates"][0]["command"]
        argv = shlex.split(tpl_cmd)
        self.assertEqual(argv[0], "wisemem")
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            rc = core_cli.main(argv[1:])
        self.assertEqual(rc, 0)
        new_id = out.getvalue().strip()
        loaded = next(x for x in sim.load_attempts(store_with_space) if x["id"] == new_id)
        self.assertEqual(loaded["predicted"], [hostile_case])


class ConvertersTest(BaseV040Test):
    def test_case_map_rows_jsonl_csv_and_measure_integration(self) -> None:
        # 1. case-map
        cm_in = self.tmp / "cm.json"
        cm_in.write_text(json.dumps({"cases": BEFORE, "detail": {"case_01:guard": "0/3"}}), encoding="utf-8")
        cm_out = self.tmp / "cm.eval.json"
        res_cm = converters.convert_file(
            fmt="case-map",
            input_path=cm_in,
            output_path=cm_out,
            evaluator_id="custom-eval",
            benchmark_id="pack-1",
            candidate_ref="abc1234",
            instrument={"judge": "v1"},
            labels={"model": "gpt-5"},
        )
        self.assertFalse(res_cm["measured_at_supplied"])
        self.assertIn("conversion time", res_cm["timing_note"])
        doc_cm = json.loads(cm_out.read_text(encoding="utf-8"))
        self.assertEqual(doc_cm["source_sha256"], hashlib.sha256(cm_in.read_bytes()).hexdigest())
        self.assertEqual(doc_cm["candidate_ref"], "abc1234")
        self.assertIn("revision", doc_cm["stated_by_author"])
        self.assertIn("benchmark", doc_cm["stated_by_author"])
        self.assertIn("judge", doc_cm["stated_by_author"])
        self.assertIn("model", doc_cm["stated_by_author"])

        # 2. rows JSON object with nested score + threshold + JSONL
        rows_in = self.tmp / "rows.json"
        rows_in.write_text(json.dumps({
            "results": [
                {"meta": {"case": "case_01:guard"}, "scores": {"acc": 0.9}},
                {"meta": {"case": "case_01:latency"}, "scores": {"acc": 0.85}},
                {"meta": {"case": "case_02:guard"}, "scores": {"acc": 0.95}},
                {"meta": {"case": "case_02:language"}, "scores": {"acc": 0.2}},
            ]
        }), encoding="utf-8")
        rows_out = self.tmp / "rows.eval.json"
        converters.convert_file(
            fmt="rows",
            input_path=rows_in,
            output_path=rows_out,
            evaluator_id="custom-eval",
            benchmark_id="pack-1",
            instrument={"judge": "v1"},
            labels={"model": "gpt-5"},
            rows_key="results",
            case_field="meta.case",
            score_field="scores.acc",
            threshold=0.8,
            direction="gte",
            measured_at="2026-04-12T10:30:00Z",
        )
        doc_rows = json.loads(rows_out.read_text(encoding="utf-8"))
        self.assertEqual(doc_rows["cases"]["case_01:guard"], "pass")
        self.assertEqual(doc_rows["cases"]["case_02:language"], "fail")

        # Converted baseline & candidate pass directly into sim_memory.read_eval_json + measure!
        att = sim.predict(self.store, problem="conv-test", what="Converted run", files=["src/a.py"], predicted=["case_01:guard"])
        reading = sim.read_eval_json(rows_out, cm_out)
        measured = sim.measure(self.store, att["id"], reading=reading, kept=True)
        self.assertEqual([x["id"] for x in measured["measured"]["fixed"]], ["case_01:guard"])

        # CLI wisemem-convert invocation succeeds and returns JSON summary
        cli_out_path = self.tmp / "cli.eval.json"
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            rc = converters.main([
                "case-map",
                "--input", str(cm_in),
                "--output", str(cli_out_path),
                "--evaluator-id", "custom-eval",
                "--benchmark-id", "pack-1",
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["cases_count"], 4)
        # Verify private staging directory is always cleaned up after atomic publication
        self.assertEqual(list(self.tmp.glob(".wisemem-stage-*")), [])

        # 3. JSONL + passed_field
        jsonl_in = self.tmp / "rows.jsonl"
        jsonl_in.write_text('{"id":"c1","ok":true}\n{"id":"c2","ok":false}\n', encoding="utf-8")
        jsonl_out = self.tmp / "jsonl.eval.json"
        converters.convert_file(
            fmt="rows",
            input_path=jsonl_in,
            output_path=jsonl_out,
            evaluator_id="replay",
            benchmark_id="b1",
            case_field="id",
            passed_field="ok",
        )
        self.assertEqual(json.loads(jsonl_out.read_text(encoding="utf-8"))["cases"], {"c1": "pass", "c2": "fail"})

        # 4. CSV + lte score + detail
        csv_in = self.tmp / "run.csv"
        csv_in.write_text("case,latency_ms,share\nc1,120,3/3\nc2,950,1/3\n", encoding="utf-8")
        csv_out = self.tmp / "csv.eval.json"
        converters.convert_file(
            fmt="csv",
            input_path=csv_in,
            output_path=csv_out,
            evaluator_id="perf",
            benchmark_id="b1",
            case_field="case",
            score_field="latency_ms",
            threshold=500.0,
            direction="lte",
            detail_field="share",
        )
        csv_doc = json.loads(csv_out.read_text(encoding="utf-8"))
        self.assertEqual(csv_doc["cases"], {"c1": "pass", "c2": "fail"})
        self.assertEqual(csv_doc["detail"], {"c1": "3/3", "c2": "1/3"})

    def test_converter_rejects_invalid_and_hostile_inputs(self) -> None:
        out = self.tmp / "out.eval.json"

        # Duplicate JSON key
        f_dup = self.tmp / "dup.json"
        f_dup.write_text('{"a":"pass","a":"fail"}', encoding="utf-8")
        with self.assertRaises(sim.SimError):
            converters.convert_file(fmt="case-map", input_path=f_dup, output_path=out, evaluator_id="e", benchmark_id="b")

        # Duplicate case in rows
        f_dup_row = self.tmp / "duprow.json"
        f_dup_row.write_text(json.dumps([{"case": "a", "status": "pass"}, {"case": "a", "status": "fail"}]), encoding="utf-8")
        with self.assertRaises(sim.SimError):
            converters.convert_file(
                fmt="rows", input_path=f_dup_row, output_path=out, evaluator_id="e", benchmark_id="b", status_field="status"
            )

        # Boolean in score field
        f_bool = self.tmp / "boolscore.json"
        f_bool.write_text(json.dumps([{"case": "a", "score": True}]), encoding="utf-8")
        with self.assertRaises(sim.SimError):
            converters.convert_file(
                fmt="rows", input_path=f_bool, output_path=out, evaluator_id="e", benchmark_id="b", score_field="score", threshold=0.5
            )

        # NaN in score field
        f_nan = self.tmp / "nan.json"
        f_nan.write_text('[{"case":"a","score":NaN}]', encoding="utf-8")
        with self.assertRaises(sim.SimError):
            converters.convert_file(
                fmt="rows", input_path=f_nan, output_path=out, evaluator_id="e", benchmark_id="b", score_field="score", threshold=0.5
            )

        # Input == Output aliasing
        with self.assertRaises(sim.SimError):
            converters.convert_file(fmt="case-map", input_path=f_dup, output_path=f_dup, evaluator_id="e", benchmark_id="b")

        # Duplicate CSV headers, missing detail column header, and short CSV row refused
        f_csv_dup = self.tmp / "dup.csv"
        f_csv_dup.write_text("case,status,status\nc1,pass,fail\n", encoding="utf-8")
        with self.assertRaises(sim.SimError):
            converters.convert_file(
                fmt="csv", input_path=f_csv_dup, output_path=out, evaluator_id="e", benchmark_id="b", status_field="status"
            )

        f_csv_nodet = self.tmp / "nodet.csv"
        f_csv_nodet.write_text("case,status\nc1,pass\n", encoding="utf-8")
        with self.assertRaises(sim.SimError):
            converters.convert_file(
                fmt="csv",
                input_path=f_csv_nodet,
                output_path=out,
                evaluator_id="e",
                benchmark_id="b",
                status_field="status",
                detail_field="missing_col",
            )

        f_csv_short = self.tmp / "short.csv"
        f_csv_short.write_text("case,status,share\nc1,pass\n", encoding="utf-8")
        with self.assertRaises(sim.SimError):
            converters.convert_file(
                fmt="csv",
                input_path=f_csv_short,
                output_path=out,
                evaluator_id="e",
                benchmark_id="b",
                status_field="status",
                detail_field="share",
            )

        # Symlink input, symlink output, symlink output parent, and hardlink aliasing refused
        valid_in = self.tmp / "valid.json"
        valid_in.write_text('{"c1":"pass"}', encoding="utf-8")
        sym_in = self.tmp / "sym_in.json"
        sym_in.symlink_to(valid_in)
        with self.assertRaises(sim.SimError):
            converters.convert_file(fmt="case-map", input_path=sym_in, output_path=out, evaluator_id="e", benchmark_id="b")

        hard_out = self.tmp / "hard_out.json"
        os.link(valid_in, hard_out)
        with self.assertRaises(sim.SimError):
            converters.convert_file(fmt="case-map", input_path=valid_in, output_path=hard_out, evaluator_id="e", benchmark_id="b")

        sym_out = self.tmp / "sym_out.json"
        sym_out.symlink_to(self.tmp / "target_out.json")
        with self.assertRaises(sim.SimError):
            converters.convert_file(fmt="case-map", input_path=valid_in, output_path=sym_out, evaluator_id="e", benchmark_id="b")

        real_dir = self.tmp / "real_out_dir"
        real_dir.mkdir()
        sym_dir = self.tmp / "sym_out_dir"
        sym_dir.symlink_to(real_dir)
        with self.assertRaises(sim.SimError):
            converters.convert_file(
                fmt="case-map", input_path=valid_in, output_path=sym_dir / "out.json", evaluator_id="e", benchmark_id="b"
            )

        # FIFO input refused without hanging
        fifo = self.tmp / "in.fifo"
        os.mkfifo(fifo)
        with self.assertRaises(sim.SimError):
            converters.convert_file(fmt="case-map", input_path=fifo, output_path=out, evaluator_id="e", benchmark_id="b")


class TeamServerAndSyncTest(BaseV040Test):
    def _start_server(self, cfg: ServerConfig) -> tuple[str, int, object]:
        srv = create_server(cfg)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{port}", port, srv

    def _raw_request(
        self,
        port: int,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, data
        finally:
            conn.close()

    def test_server_config_validation(self) -> None:
        with self.assertRaises(sim.SimError):
            create_server(ServerConfig(store=self.store))  # No token and no unauthenticated flag
        with self.assertRaises(sim.SimError):
            create_server(ServerConfig(store=self.store, host="0.0.0.0", allow_unauthenticated_localhost=True))
        with self.assertRaises(sim.SimError):
            create_server(ServerConfig(store=self.store, write_token="too-short"))
        with self.assertRaises(sim.SimError):
            create_server(ServerConfig(store=self.store, write_token=WRITE_TOKEN, read_token=WRITE_TOKEN))
        with self.assertRaises(sim.SimError):
            create_server(ServerConfig(store=self.store, write_token=WRITE_TOKEN, webhook_secret="short"))

    def test_auth_host_headers_security_and_ui_escaping(self) -> None:
        server_store = self.tmp / "srv-store"
        xss_what = '<script>alert("xss")</script> & fix'
        att = self.make_attempt(server_store, what=xss_what, measure_after=AFTER_REG, kept=False, note='<img src=x onerror=alert(1)>')

        _, port, _ = self._start_server(
            ServerConfig(
                store=server_store,
                host="127.0.0.1",
                port=0,
                write_token=WRITE_TOKEN,
                read_token=READ_TOKEN,
                webhook_secret=WEBHOOK_SECRET,
                webhook_repos=("skyzer/self-improvement-memory",),
            )
        )

        # /healthz unauthenticated + security headers
        code, hdrs, body = self._raw_request(port, "GET", "/healthz")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["status"], "ok")
        self.assertEqual(hdrs["x-frame-options"], "DENY")
        self.assertEqual(hdrs["x-content-type-options"], "nosniff")
        self.assertEqual(hdrs["cache-control"], "no-store")
        self.assertIn("default-src 'none'", hdrs["content-security-policy"])

        # DNS rebinding Host header rejected
        code, _, _ = self._raw_request(port, "GET", "/healthz", headers={"Host": "evil.example"})
        self.assertEqual(code, 403)

        # Missing token -> 401
        code, _, _ = self._raw_request(port, "GET", "/v1/attempts")
        self.assertEqual(code, 401)

        # Read token can read API & Web UI, CANNOT PUT (403)
        read_h = {"Authorization": f"Bearer {READ_TOKEN}"}
        code, _, body = self._raw_request(port, "GET", "/v1/attempts", headers=read_h)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["total"], 1)

        code, _, body = self._raw_request(port, "GET", "/v1/why?file=src/agent.py", headers=read_h)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["matched_count"], 1)

        code, _, body = self._raw_request(port, "GET", f"/v1/check/{att['id']}", headers=read_h)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["evidence_state"], "recorded")

        code, _, body = self._raw_request(port, "GET", "/v1/audit", headers=read_h)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["counts"]["total_in_store"], 1)

        # Web Timeline UI escapes XSS and supports filtering by regressed case!
        code, _, html_body = self._raw_request(port, "GET", "/?case=case_01:latency", headers=read_h)
        self.assertEqual(code, 200)
        text = html_body.decode("utf-8")
        self.assertNotIn("<script>", text)
        self.assertNotIn("<img src=x", text)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", text)
        self.assertIn(att["id"], text)

        # Invalid decision query on UI -> 400
        code, _, _ = self._raw_request(port, "GET", "/?decision=bogus", headers=read_h)
        self.assertEqual(code, 400)

        # Read token refused on PUT -> 403
        raw_att = json.dumps(att).encode("utf-8")
        code, _, _ = self._raw_request(
            port,
            "PUT",
            f"/v1/attempts/{att['id']}",
            headers={**read_h, "Content-Type": "application/json", "Content-Length": str(len(raw_att))},
            body=raw_att,
        )
        self.assertEqual(code, 403)

        # Malformed If-Match rejected -> 400
        write_h = {"Authorization": f"Bearer {WRITE_TOKEN}", "Content-Type": "application/json"}
        for bad_im in ('""', 'W/"' + ("a" * 64) + '"', "not-hex"):
            code, _, _ = self._raw_request(
                port,
                "PUT",
                f"/v1/attempts/{att['id']}",
                headers={**write_h, "If-Match": bad_im},
                body=raw_att,
            )
            self.assertEqual(code, 400, f"expected 400 for If-Match={bad_im}")

        # POST /v1/pr-files-why works with read token
        pr_req = json.dumps({"files": ["src/agent.py"]}).encode("utf-8")
        code, _, pr_body = self._raw_request(
            port, "POST", "/v1/pr-files-why", headers={**read_h, "Content-Type": "application/json"}, body=pr_req
        )
        self.assertEqual(code, 200)
        self.assertIn("markdown", json.loads(pr_body))

        # GitHub webhook: bad signature -> 401, valid ping -> 200, replay -> duplicate_delivery, wrong repo -> 403
        wh_payload = json.dumps({
            "action": "opened",
            "repository": {"full_name": "skyzer/self-improvement-memory"},
            "pull_request": {"number": 42},
        }).encode("utf-8")
        sig = "sha256=" + hmac.new(WEBHOOK_SECRET.encode("utf-8"), wh_payload, hashlib.sha256).hexdigest()

        code, _, _ = self._raw_request(
            port,
            "POST",
            "/v1/webhook/github",
            headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": "sha256=deadbeef"},
            body=wh_payload,
        )
        self.assertEqual(code, 401)

        code, _, wh_resp = self._raw_request(
            port,
            "POST",
            "/v1/webhook/github",
            headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "deliv-1", "X-Hub-Signature-256": sig},
            body=wh_payload,
        )
        self.assertEqual(code, 202)
        parsed_wh = json.loads(wh_resp)
        self.assertFalse(parsed_wh["duplicate_delivery"])
        self.assertIn("do not include the changed-file list", parsed_wh["note"])

        # Duplicate delivery detected
        code, _, wh_resp2 = self._raw_request(
            port,
            "POST",
            "/v1/webhook/github",
            headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "deliv-1", "X-Hub-Signature-256": sig},
            body=wh_payload,
        )
        self.assertEqual(code, 202)
        self.assertTrue(json.loads(wh_resp2)["duplicate_delivery"])

        # Missing X-GitHub-Delivery header -> 400
        code, _, _ = self._raw_request(
            port,
            "POST",
            "/v1/webhook/github",
            headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": sig},
            body=wh_payload,
        )
        self.assertEqual(code, 400)

        # Disallowed repository -> 403
        other_repo = json.dumps({"repository": {"full_name": "evil/repo"}}).encode("utf-8")
        other_sig = "sha256=" + hmac.new(WEBHOOK_SECRET.encode("utf-8"), other_repo, hashlib.sha256).hexdigest()
        code, _, _ = self._raw_request(
            port,
            "POST",
            "/v1/webhook/github",
            headers={"X-GitHub-Event": "ping", "X-GitHub-Delivery": "deliv-other", "X-Hub-Signature-256": other_sig},
            body=other_repo,
        )
        self.assertEqual(code, 403)

        # Transfer-Encoding: chunked rejected -> 411; duplicate Content-Length -> 400
        code, _, _ = self._raw_request(
            port,
            "POST",
            "/v1/pr-files-why",
            headers={**read_h, "Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            body=b"0\r\n\r\n",
        )
        self.assertEqual(code, 411)

        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            raw_http = (
                f"POST /v1/pr-files-why HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Authorization: Bearer {READ_TOKEN}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 2\r\n"
                f"Content-Length: 2\r\n"
                f"Connection: close\r\n\r\n{{}}"
            ).encode("ascii")
            sock.sendall(raw_http)
            resp_raw = sock.recv(4096)
        self.assertIn(b"400 Bad Request", resp_raw)

        # Unconfigured webhook server returns 503
        _, no_wh_port, _ = self._start_server(ServerConfig(store=server_store, host="127.0.0.1", port=0, write_token=WRITE_TOKEN))
        code, _, _ = self._raw_request(no_wh_port, "POST", "/v1/webhook/github", body=b"{}")
        self.assertEqual(code, 503)

    def test_wildcard_host_allows_docker_healthcheck_blocks_rebinding(self) -> None:
        srv = create_server(ServerConfig(store=self.tmp / "wild", host="0.0.0.0", port=0, write_token=WRITE_TOKEN))
        port = srv.server_address[1]
        self.addCleanup(srv.server_close)
        self.assertIn(f"127.0.0.1:{port}", srv.allowed_hosts)
        self.assertNotIn("evil.com", srv.allowed_hosts)

    def test_bidirectional_sync_upgrades_conflicts_and_transport_hardening(self) -> None:
        server_store = self.tmp / "srv-sync"
        local_store = self.tmp / "local-sync"
        base_url, _, _ = self._start_server(ServerConfig(store=server_store, host="127.0.0.1", port=0, write_token=WRITE_TOKEN))

        # Local-only attempt, remote-only attempt, shared unmeasured upgraded locally, shared unmeasured upgraded remotely, and conflict!
        a_local = self.make_attempt(local_store, what="Local only")
        a_remote = self.make_attempt(server_store, what="Remote only")

        # Shared -> upgraded on local
        a_up_local = self.make_attempt(local_store, what="Upgrade on local")
        sim.import_attempt(server_store, a_up_local)
        r_loc = sim.read_eval_json(self.write_eval_doc("ul_a", AFTER_FIX), self.write_eval_doc("ul_b", BEFORE))
        sim.measure(local_store, a_up_local["id"], reading=r_loc, kept=True)

        # Shared -> upgraded on remote
        a_up_rem = self.make_attempt(server_store, what="Upgrade on remote")
        sim.import_attempt(local_store, a_up_rem)
        r_rem = sim.read_eval_json(self.write_eval_doc("ur_a", AFTER_FIX), self.write_eval_doc("ur_b", BEFORE))
        sim.measure(server_store, a_up_rem["id"], reading=r_rem, kept=False, note="remote drop")

        # Conflicting amendment (same id, different what)
        a_conf = self.make_attempt(local_store, what="Original text")
        sim.import_attempt(server_store, a_conf)
        sim.amend(local_store, a_conf["id"], what="Local amendment")

        os.environ["TEST_WISEMEM_TOK"] = WRITE_TOKEN
        self.addCleanup(lambda: os.environ.pop("TEST_WISEMEM_TOK", None))

        # Dry run writes nothing
        dry = sync_store(local_store, remote=base_url, token_env="TEST_WISEMEM_TOK", dry_run=True)
        self.assertEqual(dry["pushed"], [a_local["id"]])
        self.assertEqual(dry["pulled"], [a_remote["id"]])
        self.assertEqual(dry["upgraded_remote"], [a_up_local["id"]])
        self.assertEqual(dry["upgraded_local"], [a_up_rem["id"]])
        self.assertEqual(len(dry["conflicts"]), 1)
        self.assertFalse(dry["ok"])
        self.assertNotIn(a_remote["id"], [x["id"] for x in sim.load_attempts(local_store)])

        # Real sync applies non-conflicting changes and reports conflict without overwriting
        res = sync_store(local_store, remote=base_url, token_env="TEST_WISEMEM_TOK")
        self.assertEqual(res["pushed"], [a_local["id"]])
        self.assertEqual(res["pulled"], [a_remote["id"]])
        self.assertEqual(res["upgraded_remote"], [a_up_local["id"]])
        self.assertEqual(res["upgraded_local"], [a_up_rem["id"]])
        self.assertEqual(len(res["conflicts"]), 1)
        self.assertFalse(res["ok"])

        # Verify conflict was NOT overwritten on either side
        loc_conf = next(x for x in sim.load_attempts(local_store) if x["id"] == a_conf["id"])
        rem_conf = next(x for x in sim.load_attempts(server_store) if x["id"] == a_conf["id"])
        self.assertEqual(loc_conf["what"], "Local amendment")
        self.assertEqual(rem_conf["what"], "Original text")

        # CLI wisemem-agent sync exits 1 when conflicts remain
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            rc_conf = agent_cli.main([
                "--store", str(local_store), "sync", "--remote", base_url, "--token-env", "TEST_WISEMEM_TOK", "--output", "json"
            ])
        self.assertEqual(rc_conf, 1)
        self.assertFalse(json.loads(out.getvalue())["ok"])

        # Snapshot-verified keyset pagination & byte-bounded page splitting test
        page_store = self.tmp / "page-store"
        for idx in range(5):
            self.make_attempt(page_store, what=f"Item {idx}")
        p_url, p_port, _ = self._start_server(ServerConfig(store=page_store, host="127.0.0.1", port=0, write_token=WRITE_TOKEN))
        h = {"Authorization": f"Bearer {WRITE_TOKEN}"}
        code, _, p1 = self._raw_request(p_port, "GET", "/v1/attempts?limit=2", headers=h)
        self.assertEqual(code, 200)
        d1 = json.loads(p1)
        self.assertEqual(len(d1["attempts"]), 2)
        self.assertTrue(d1["has_more"])
        self.assertIsNotNone(d1["next_cursor"])
        snap = d1["store_etag"]

        # Mutate store mid-pagination -> stale snapshot MUST return 409!
        self.make_attempt(page_store, what="Mid-flight insert")
        code, _, _ = self._raw_request(
            p_port, "GET", f"/v1/attempts?limit=2&after={d1['next_cursor']}&snapshot={snap}", headers=h
        )
        self.assertEqual(code, 409)

        # Force tiny MAX_PAGE_BYTES (1 byte) so every page returns 1 record and verify sync pulls all 6 cleanly!
        old_max_page = cloud_server.MAX_PAGE_BYTES
        cloud_server.MAX_PAGE_BYTES = 1
        try:
            pull_target = self.tmp / "pull-all"
            pulled_res = sync_store(pull_target, remote=p_url, token_env="TEST_WISEMEM_TOK", direction="pull")
            self.assertTrue(pulled_res["ok"])
            self.assertEqual(len(pulled_res["pulled"]), 6)
        finally:
            cloud_server.MAX_PAGE_BYTES = old_max_page

        # Transport hardening: non-loopback HTTP refused, userinfo refused, redirects refused
        with self.assertRaises(sim.SimError):
            sync_store(local_store, remote="http://example.com", token_env="TEST_WISEMEM_TOK")
        with self.assertRaises(sim.SimError):
            sync_store(local_store, remote="https://user:pass@example.com", token_env="TEST_WISEMEM_TOK")

        # Redirect server must be refused and MUST NOT leak token
        leaked: list[str] = []

        class _RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/trap"):
                    leaked.append(self.headers.get("Authorization", ""))
                    self.send_response(200)
                    self.end_headers()
                    return
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/trap")
                self.end_headers()

        r_srv = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
        r_port = r_srv.server_address[1]
        threading.Thread(target=r_srv.serve_forever, daemon=True).start()
        self.addCleanup(r_srv.server_close)
        self.addCleanup(r_srv.shutdown)

        with self.assertRaises(sim.SimError) as rctx:
            sync_store(local_store, remote=f"http://127.0.0.1:{r_port}", token_env="TEST_WISEMEM_TOK")
        self.assertIn("redirect", str(rctx.exception).lower())
        self.assertNotIn(WRITE_TOKEN, str(rctx.exception))
        self.assertEqual(leaked, [])


class EntrypointSmokeTest(unittest.TestCase):
    def test_all_modules_run_version_cleanly(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        for mod, expected in (
            ("sim_memory.cli", sim.__version__),
            ("wisemem_agent.cli", f"wisemem-agent {sim.__version__}"),
            ("wisemem_agent.mcp", f"wisemem-mcp {sim.__version__}"),
            ("wisemem_cloud.server", f"wisemem-server {sim.__version__}"),
            ("wisemem_cloud.converters", f"wisemem-convert {sim.__version__}"),
        ):
            proc = subprocess.run([sys.executable, "-m", mod, "--version"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"{mod} failed: {proc.stderr}")
            self.assertIn(expected, proc.stdout)

    def test_mcp_subprocess_clean_stdio(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        with tempfile.TemporaryDirectory() as td:
            oversized_mb = ("\u3000" * (MAX_FRAME_BYTES // 3 + 10)) + json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}) + "\n"
            req = (
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
                + oversized_mb
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
            )
            proc = subprocess.run(
                [sys.executable, "-m", "wisemem_agent.mcp", "--store", str(Path(td) / "store"), "--read-only"],
                input=req,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = [json.loads(line) for line in proc.stdout.splitlines()]
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["id"], 1)
            self.assertEqual(lines[1]["error"]["code"], -32600)
            self.assertEqual(lines[2]["id"], 2)


if __name__ == "__main__":
    unittest.main()
