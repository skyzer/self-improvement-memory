"""Tests for v0.7.0: harness-agnostic auto-discovery, automatic model-switch detection, zero-hurt gating & universal init."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import wisemem as sim  # noqa: E402
from wisemem_agent import cli as agent_cli  # noqa: E402
from wisemem_agent.detect import detect_runtime, discover_agents, format_discover_text  # noqa: E402
from wisemem_agent.hooks import (  # noqa: E402
    build_agents_md_block,
    build_hook_config,
    format_gemini_hook_output,
    init_agent_integrations,
    pre_edit,
    session_start,
    write_agents_md,
)
from wisemem_agent.record import record_measurement  # noqa: E402
from wisemem_agent.workbench import build_upgrade_plan  # noqa: E402


def _junit_xml(cases: list[tuple[str, str, str]]) -> str:
    body = []
    for cls, name, status in cases:
        if status == "pass":
            body.append(f'  <testcase classname="{cls}" name="{name}"/>')
        elif status == "fail":
            body.append(f'  <testcase classname="{cls}" name="{name}"><failure message="failed"/></testcase>')
        else:
            body.append(f'  <testcase classname="{cls}" name="{name}"><skipped/></testcase>')
    return '<testsuite name="suite">\n' + "\n".join(body) + "\n</testsuite>\n"


class V070AutoModelSwitchAndInitTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def _make_fake_home(self) -> Path:
        home = self.tmp / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".codex").mkdir(parents=True)
        (home / ".gemini" / "antigravity-cli").mkdir(parents=True)

        # Include fake secret keys in env sections to verify detect_runtime NEVER leaks or reads them.
        (home / ".claude" / "settings.json").write_text(
            json.dumps({
                "model": "claude-fable-5-2",
                "effortLevel": "high",
                "env": {"ANTHROPIC_API_KEY": "sk-secret-must-never-appear"},
            }),
            encoding="utf-8",
        )
        (home / ".codex" / "config.toml").write_text(
            'model = "gpt-6.2-astra"\nmodel_reasoning_effort = "xhigh"\n[env]\nOPENAI_API_KEY = "sk-codex-secret"\n',
            encoding="utf-8",
        )
        (home / ".gemini" / "settings.json").write_text(
            json.dumps({"model": "gemini-3.5-pro"}),
            encoding="utf-8",
        )
        (home / ".gemini" / "antigravity-cli" / "settings.json").write_text(
            json.dumps({"model": "Gemini 4 Neon (XHigh)"}),
            encoding="utf-8",
        )
        return home

    def test_detect_runtime_across_harnesses_precedence_and_symlink_safety(self) -> None:
        home = self._make_fake_home()

        # 1. Antigravity / Gemini Neon detected automatically
        rt_agy = detect_runtime(env={"ANTIGRAVITY_AGENT": "1"}, home=home)
        self.assertEqual(rt_agy["harness"], "antigravity")
        self.assertEqual(rt_agy["model"], "Gemini 4 Neon (XHigh)")
        self.assertEqual(rt_agy["source"], "home-config")

        # 2. Claude Code running INSIDE an Antigravity terminal still detects Claude Code (inner CLI beats outer IDE)
        rt_claude = detect_runtime(env={"ANTIGRAVITY_AGENT": "1", "CLAUDECODE": "1"}, home=home)
        self.assertEqual(rt_claude["harness"], "claude-code")
        self.assertEqual(rt_claude["model"], "claude-fable-5-2")
        self.assertEqual(rt_claude["effort"], "high")
        self.assertNotIn("secret", json.dumps(rt_claude))

        # 3. Codex running inside an Antigravity terminal detects Codex + TOML model & effort
        rt_codex = detect_runtime(env={"ANTIGRAVITY_AGENT": "1", "CODEX_THREAD_ID": "t-123"}, home=home)
        self.assertEqual(rt_codex["harness"], "codex")
        self.assertEqual(rt_codex["model"], "gpt-6.2-astra")
        self.assertEqual(rt_codex["effort"], "xhigh")
        self.assertNotIn("secret", json.dumps(rt_codex))

        # 4. Codex active profile overrides top-level model
        (home / ".codex" / "config.toml").write_text(
            'profile = "fast"\nmodel = "gpt-6.2-astra"\n[profiles.fast]\nmodel = "gpt-6.2-mini"\nmodel_reasoning_effort = "low"\n',
            encoding="utf-8",
        )
        rt_prof = detect_runtime(env={"CODEX_CI": "1"}, home=home)
        self.assertEqual(rt_prof["model"], "gpt-6.2-mini")
        self.assertEqual(rt_prof["effort"], "low")

        # 5. Gemini CLI hook payload overrides inherited outer IDE env & live /model switch overrides home config
        rt_gem = detect_runtime(
            stdin_payload={"hook_event_name": "BeforeTool", "tool_name": "write_file", "model": "gemini-4-flash"},
            env={"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_MODEL": "outer-antigravity-model"},
            home=home,
        )
        self.assertEqual(rt_gem["harness"], "gemini-cli")
        self.assertEqual(rt_gem["model"], "gemini-4-flash")
        self.assertEqual(rt_gem["source"], "hook-stdin")

        # 5b. Gemini CLI hook WITHOUT payload model MUST NOT inherit outer Antigravity env model/effort!
        rt_gem_no_model = detect_runtime(
            stdin_payload={"hook_event_name": "BeforeTool", "tool_name": "write_file"},
            env={"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_MODEL": "outer-model", "ANTIGRAVITY_EFFORT": "xhigh"},
            home=home,
        )
        self.assertEqual(rt_gem_no_model["harness"], "gemini-cli")
        self.assertEqual(rt_gem_no_model["model"], "gemini-3.5-pro")
        self.assertIsNone(rt_gem_no_model["effort"])
        self.assertEqual(rt_gem_no_model["source"], "home-config")

        # 6. Plain shell with no active harness env does not guess falsely
        rt_none = detect_runtime(env={}, home=home)
        self.assertIsNone(rt_none["harness"])
        self.assertIsNone(rt_none["model"])
        self.assertEqual(rt_none["source"], "none")

        # 7. Symlinked settings.json and deeply nested JSON (RecursionError) are ignored safely
        secret_target = self.tmp / "outside.json"
        secret_target.write_text(json.dumps({"model": "leaked-model"}), encoding="utf-8")
        sym_home = self.tmp / "sym-home"
        (sym_home / ".claude").mkdir(parents=True)
        os.symlink(secret_target, sym_home / ".claude" / "settings.json")
        rt_sym = detect_runtime(env={"CLAUDECODE": "1"}, home=sym_home)
        self.assertEqual(rt_sym["harness"], "claude-code")
        self.assertIsNone(rt_sym["model"])

        deep_home = self.tmp / "deep-home"
        (deep_home / ".claude").mkdir(parents=True)
        (deep_home / ".claude" / "settings.json").write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
        rt_deep = detect_runtime(env={"CLAUDECODE": "1"}, home=deep_home)
        self.assertEqual(rt_deep["harness"], "claude-code")
        self.assertIsNone(rt_deep["model"])

    def test_zero_hurt_pre_edit_and_automatic_model_switch_across_record_session_and_upgrade(self) -> None:
        repo = self.tmp / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "clean.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "src" / "tricky.py").write_text("y = 1\n", encoding="utf-8")
        store = repo / "sim-log"

        # 1. Missing store -> 100% silent (0 bytes) on both pre-edit and session-start!
        rt_claude = {"schema": "sim.runtime.v1", "harness": "claude-code", "model": "claude-fable-5-2", "effort": "high", "source": "home-config"}
        rt_gemini = {"schema": "sim.runtime.v1", "harness": "antigravity", "model": "Gemini 4 Neon (XHigh)", "effort": None, "source": "home-config"}
        rt_codex = {"schema": "sim.runtime.v1", "harness": "codex", "model": "gpt-6.2-astra", "effort": "xhigh", "source": "home-config"}

        pe_absent = pre_edit(store, files=["src/clean.py"], repo_root=repo, runtime=rt_claude)
        self.assertEqual(pe_absent["context"], "")
        self.assertEqual(format_gemini_hook_output(pe_absent, event="BeforeTool"), "{}\n")

        ss_absent = session_start(store, runtime=rt_claude)
        self.assertEqual(ss_absent["context"], "")
        self.assertFalse(ss_absent["store_exists"])

        # 2. Record a clean kept fix under Claude Code at t=00:01 via record_measurement (auto-stamps model & harness!)
        base_xml = self.tmp / "base.xml"
        after_xml = self.tmp / "after.xml"
        base_xml.write_text(_junit_xml([("t", "test_clean", "fail"), ("t", "test_guard", "pass")]), encoding="utf-8")
        after_xml.write_text(_junit_xml([("t", "test_clean", "pass"), ("t", "test_guard", "pass")]), encoding="utf-8")
        os.utime(after_xml, (1796947300, 1796947300))  # 2026-12-10T23:01:40Z (after prediction clock below!)

        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:01:00Z"):
            att1 = sim.predict(store, problem="clean-fix", what="Keep clean workaround", files=["src/clean.py"], predicted=["t::test_clean"])
            rec1 = record_measurement(
                store,
                att1["id"],
                results=after_xml,
                baseline=base_xml,
                fmt="junit",
                kept=True,
                benchmark="unit",
                runtime=rt_claude,
            )
        self.assertEqual(rec1["attempt"]["measured"]["setting"]["labels"]["model"], "claude-fable-5-2")
        self.assertEqual(rec1["attempt"]["measured"]["setting"]["labels"]["harness"], "claude-code")
        self.assertTrue(sim.validate_attempt(rec1["attempt"]))

        # 3. ZERO HURT: Same model editing src/clean.py -> 0 bytes in risk-only mode (default), full output in mode="all"
        pe_same = pre_edit(store, files=["src/clean.py"], repo_root=repo, runtime=rt_claude)
        self.assertEqual(pe_same["matched_count"], 1)
        self.assertEqual(pe_same["risk_count"], 0)
        self.assertEqual(pe_same["context"], "")

        pe_all = pre_edit(store, files=["src/clean.py"], repo_root=repo, runtime=rt_claude, mode="all")
        self.assertIn("Keep clean workaround", pe_all["context"])

        # Session start under same model -> 0 bytes (completely silent!)
        ss_same = session_start(store, runtime=rt_claude)
        self.assertFalse(ss_same["model_switch_detected"])
        self.assertEqual(ss_same["flagged_files"], [])
        self.assertEqual(ss_same["context"], "")

        # 4. AUTOMATIC MODEL SWITCH: Switch to Antigravity / Gemini 4 Neon (XHigh) with ZERO manual flags!
        ss_switched = session_start(store, runtime=rt_gemini)
        self.assertTrue(ss_switched["model_switch_detected"])
        self.assertEqual(len(ss_switched["model_drift"]), 1)
        self.assertEqual(ss_switched["flagged_files"], ["src/clean.py"])
        self.assertIn("MODEL SWITCH DETECTED", ss_switched["context"])
        self.assertIn("Flagged files", ss_switched["context"])
        self.assertIn("claude-fable-5-2", ss_switched["context"])
        self.assertIn("Gemini 4 Neon (XHigh)", ss_switched["context"])

        pe_switched = pre_edit(store, files=["src/clean.py"], repo_root=repo, runtime=rt_gemini)
        self.assertEqual(pe_switched["risk_count"], 1)
        self.assertIn("MODEL-DRIFT", pe_switched["context"])
        self.assertIn("claude-fable-5-2", pe_switched["context"])
        self.assertIn("Gemini 4 Neon (XHigh)", pe_switched["context"])

        # 5. Drift MUST NOT clear on same-second tie, unrelated file, unrelated benchmark, or dropped attempt!
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:01:00Z"):
            att_tie = sim.predict(store, problem="clean-fix", what="Same-second tie", files=["src/clean.py"], predicted=["t::test_clean"])
            record_measurement(store, att_tie["id"], results=after_xml, baseline=base_xml, fmt="junit", kept=True, benchmark="unit", runtime=rt_gemini)
        self.assertTrue(session_start(store, runtime=rt_gemini)["model_switch_detected"])

        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:02:00Z"):
            att_other_file = sim.predict(store, problem="clean-fix", what="Other file", files=["src/tricky.py"], predicted=["t::test_clean"])
            record_measurement(store, att_other_file["id"], results=after_xml, baseline=base_xml, fmt="junit", kept=True, benchmark="unit", runtime=rt_gemini)
            att_other_bench = sim.predict(store, problem="clean-fix", what="Other benchmark", files=["src/clean.py"], predicted=["t::test_clean"])
            record_measurement(store, att_other_bench["id"], results=after_xml, baseline=base_xml, fmt="junit", kept=True, benchmark="integration", runtime=rt_gemini)
            att_dropped_gem = sim.predict(store, problem="clean-fix", what="Dropped Gemini run", files=["src/clean.py"], predicted=["t::test_clean"])
            record_measurement(store, att_dropped_gem["id"], results=after_xml, baseline=base_xml, fmt="junit", kept=False, benchmark="unit", runtime=rt_gemini)
        self.assertTrue(session_start(store, runtime=rt_gemini)["model_switch_detected"])
        # Auto upgrade-plan stays consistent even though dropped/other-benchmark Gemini runs exist!
        auto_plan = build_upgrade_plan(store, runtime=rt_gemini)
        self.assertEqual(auto_plan["schema"], "sim.upgrade_plan.v1")
        self.assertTrue(auto_plan["reference"]["auto_detected"])
        self.assertEqual(auto_plan["counts"]["different_setting_kept"], 1)
        self.assertEqual(auto_plan["counts"]["command_templates"], 1)

        # 6. Re-recording an OLD result file MUST NOT clear drift; a fresh strictly newer result DOES clear drift!
        clean_store = repo / "sim-log-clean"
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:01:00Z"):
            c1 = sim.predict(clean_store, problem="clean-fix", what="Claude fix", files=["src/clean.py"], predicted=["t::test_clean"])
            record_measurement(clean_store, c1["id"], results=after_xml, baseline=base_xml, fmt="junit", kept=True, benchmark="unit", runtime=rt_claude)
        self.assertTrue(session_start(clean_store, runtime=rt_gemini)["model_switch_detected"])

        # Attempting to clear drift with the OLD 23:01:40Z result file must be rejected!
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:02:00Z"):
            c_old = sim.predict(clean_store, problem="clean-fix", what="Re-recorded old xml", files=["src/clean.py"], predicted=["t::test_clean"])
            record_measurement(clean_store, c_old["id"], results=after_xml, baseline=base_xml, fmt="junit", kept=True, benchmark="unit", runtime=rt_gemini)
        self.assertTrue(session_start(clean_store, runtime=rt_gemini)["model_switch_detected"])

        # A genuinely fresh result file (23:02:30Z > prediction 23:02:00Z and > prior result 23:01:40Z) clears drift!
        fresh_store = repo / "sim-log-fresh"
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:01:00Z"):
            f1 = sim.predict(fresh_store, problem="clean-fix", what="Claude fix", files=["src/clean.py"], predicted=["t::test_clean"])
            record_measurement(fresh_store, f1["id"], results=after_xml, baseline=base_xml, fmt="junit", kept=True, benchmark="unit", runtime=rt_claude)
        after_xml_v2 = self.tmp / "after-v2.xml"
        after_xml_v2.write_text(_junit_xml([("t", "test_clean", "pass"), ("t", "test_guard", "pass")]), encoding="utf-8")
        os.utime(after_xml_v2, (1796947350, 1796947350))  # 2026-12-10T23:02:30Z
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:02:00Z"):
            f2 = sim.predict(fresh_store, problem="clean-fix", what="Re-verified on Gemini Neon", files=["src/clean.py"], predicted=["t::test_clean"])
            record_measurement(fresh_store, f2["id"], results=after_xml_v2, baseline=base_xml, fmt="junit", kept=True, benchmark="unit", runtime=rt_gemini)
        ss_cleared = session_start(fresh_store, runtime=rt_gemini)
        self.assertFalse(ss_cleared["model_switch_detected"])
        self.assertEqual(ss_cleared["flagged_files"], [])
        self.assertFalse(ss_cleared["flagged_files_truncated"])
        self.assertEqual(ss_cleared["context"], "")
        pe_cleared = pre_edit(fresh_store, files=["src/clean.py"], repo_root=repo, runtime=rt_gemini)
        self.assertEqual(pe_cleared["context"], "")
        self.assertEqual(build_upgrade_plan(fresh_store, runtime=rt_gemini)["counts"]["different_setting_kept"], 0)

        # 6b. Truncated flagged-files index explicitly marks TRUNCATED (including with a tight max_chars / long store path!)
        many_store = repo / "sim-log-many"
        many_files = [f"src/very_long_module_name_{i:02d}.py" for i in range(25)]
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:01:00Z"):
            m_att = sim.predict(many_store, problem="many-files", what="Big refactor", files=many_files, predicted=["t::test_clean"])
            record_measurement(many_store, m_att["id"], results=after_xml, baseline=base_xml, fmt="junit", kept=False, note="regressed", benchmark="unit", runtime=rt_claude)
        ss_many = session_start(many_store, runtime=rt_claude, max_chars=450)
        self.assertTrue(ss_many["flagged_files_truncated"])
        self.assertEqual(len(ss_many["flagged_files"]), 25)
        self.assertIn("Flagged files (TRUNCATED", ss_many["context"])
        self.assertNotIn("complete list", ss_many["context"])

        # 7. Dropped regression trap on src/tricky.py persists across unmeasured predictions & non-resolving drops,
        #    and clears ONLY after a strictly later covering clean kept fix!
        reg_xml = self.tmp / "reg.xml"
        reg_xml.write_text(_junit_xml([("t", "test_clean", "pass"), ("t", "test_guard", "fail")]), encoding="utf-8")
        os.utime(reg_xml, (1796947400, 1796947400))
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:03:00Z"):
            att3 = sim.predict(store, problem="tricky-fix", what="Rewrite cache key", files=["src/tricky.py"], predicted=["t::test_clean"])
            record_measurement(
                store, att3["id"], results=reg_xml, baseline=base_xml, fmt="junit",
                kept=False, note="broke test_guard on B2B traffic", benchmark="unit", runtime=rt_codex,
            )
        # Later unmeasured prediction + later dropped attempt without regression MUST NOT clear the trap!
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:04:00Z"):
            sim.predict(store, problem="tricky-fix", what="Unmeasured next try", files=["src/tricky.py"], predicted=["t::test_clean"])
            att_drop2 = sim.predict(store, problem="tricky-fix", what="No-op drop", files=["src/tricky.py"], predicted=["t::test_clean"])
            record_measurement(store, att_drop2["id"], results=base_xml, baseline=base_xml, fmt="junit", kept=False, benchmark="unit", runtime=rt_codex)

        pe_trap = pre_edit(store, files=["src/tricky.py"], repo_root=repo, runtime=rt_codex)
        self.assertIn("DROPPED", pe_trap["context"])
        self.assertIn("broke test_guard on B2B traffic", pe_trap["context"])
        self.assertLess(len(pe_trap["context"]), 700)

        ss_codex = session_start(store, runtime=rt_codex)
        self.assertTrue(ss_codex["model_switch_detected"])
        self.assertEqual(len(ss_codex["unresolved_dropped_traps"]), 1)
        self.assertIn("UNRESOLVED DROPPED REGRESSION TRAPS", ss_codex["context"])
        self.assertIn("src/tricky.py", ss_codex["flagged_files"])

        # 7b. Risk-only pre-edit surfaces ALL core audit flags (including prediction_written_after_results)!
        flag_store = repo / "sim-log-flags"
        old_xml = self.tmp / "old-after.xml"
        old_xml.write_text(_junit_xml([("t", "test_clean", "pass"), ("t", "test_guard", "pass")]), encoding="utf-8")
        os.utime(old_xml, (1600000000, 1600000000))  # 2020 -> results_time < predicted_at!
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:05:00Z"):
            f_att = sim.predict(flag_store, problem="late-pred", what="Late prediction kept", files=["src/clean.py"], predicted=["t::test_clean"])
            record_measurement(flag_store, f_att["id"], results=old_xml, baseline=base_xml, fmt="junit", kept=True, benchmark="unit", runtime=rt_claude)
        pe_late = pre_edit(flag_store, files=["src/clean.py"], repo_root=repo, runtime=rt_claude)
        self.assertIn("FLAGGED-KEPT", pe_late["context"])
        self.assertIn("prediction_written_after_results", pe_late["context"])
        self.assertEqual(session_start(flag_store, runtime=rt_claude)["flagged_files"], ["src/clean.py"])

        # 8. Global hook launched from a different cwd resolves relative `sim-log` via payload `cwd`
        global_payload = json.dumps({
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo / "src" / "tricky.py")},
        })
        pe_global = pre_edit(Path("sim-log"), stdin_text=global_payload, runtime=rt_codex)
        self.assertIn("DROPPED", pe_global["context"])
        self.assertIn("broke test_guard on B2B traffic", pe_global["context"])
        ss_global = session_start(Path("sim-log"), stdin_text=json.dumps({"cwd": str(repo)}), runtime=rt_codex)
        self.assertTrue(ss_global["model_switch_detected"])

    def test_universal_discover_init_agents_md_and_future_agent_auto_wiring(self) -> None:
        home = self.tmp / "home"
        repo = self.tmp / "my-project"
        repo.mkdir()
        # Initially ONLY Claude Code is installed on this machine
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "settings.json").write_text(json.dumps({"model": "claude-fable-5-2", "hooks": {}}), encoding="utf-8")
        (repo / "AGENTS.md").write_text("# Team Instructions\n\nBe kind.\n", encoding="utf-8")

        # Dry-run writes NOTHING
        dry = init_agent_integrations(repo_root=repo, home=home, env={}, path_env="", scope="both", apply=False)
        self.assertFalse(dry["applied"])
        self.assertEqual(dry["installed_agents"], ["claude-code"])
        self.assertNotIn("wisemem:start", (repo / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertFalse((repo / ".claude").exists())

        # Apply wires repo AGENTS.md + .claude/settings.local.json + global ~/.claude/{settings.json,CLAUDE.md}
        applied = init_agent_integrations(repo_root=repo, home=home, env={}, path_env="", scope="both", apply=True)
        self.assertTrue(applied["applied"])
        agents_text = (repo / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("# Team Instructions", agents_text)
        self.assertIn("Be kind.", agents_text)
        self.assertIn("<!-- wisemem:start -->", agents_text)
        self.assertIn("<!-- wisemem:end -->", agents_text)
        self.assertTrue((repo / ".claude" / "settings.local.json").is_file())
        self.assertFalse((repo / ".codex").exists())
        self.assertFalse((repo / ".gemini").exists())

        # Verify generated Claude hook commands include both SessionStart and PreToolUse and are shlex-valid
        g_claude = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(len(g_claude["hooks"]["SessionStart"]), 1)
        self.assertEqual(len(g_claude["hooks"]["PreToolUse"]), 1)
        self.assertEqual(shlex.split(g_claude["hooks"]["SessionStart"][0]["hooks"][0]["command"])[:4], ["wisemem-agent", "--store", "sim-log", "session-start"])

        # Idempotent re-run produces zero changes
        again = init_agent_integrations(repo_root=repo, home=home, env={}, path_env="", scope="both", apply=True)
        self.assertTrue(all(not a["changed"] for a in again["actions"]))

        # FUTURE AGENT AUTO-DISCOVERY: user later installs Codex + Gemini CLI + Antigravity!
        (home / ".codex").mkdir(parents=True)
        (home / ".codex" / "config.toml").write_text('model = "gpt-6.2-astra"\n', encoding="utf-8")
        (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        (home / ".gemini" / "settings.json").write_text(json.dumps({"model": "gemini-3.5-pro"}), encoding="utf-8")
        (home / ".gemini" / "antigravity-cli" / "settings.json").write_text(
            json.dumps({"model": "Gemini 4 Neon (XHigh)"}), encoding="utf-8"
        )

        disc = discover_agents(repo_root=repo, home=home, env={"ANTIGRAVITY_AGENT": "1"}, path_env="")
        self.assertEqual(disc["schema"], "sim.discover.v1")
        self.assertEqual(set(disc["installed_agents"]), {"claude-code", "codex", "gemini-cli", "antigravity"})
        self.assertIn("codex", disc["unwired_installed_agents"])
        self.assertIn("gemini-cli", disc["unwired_installed_agents"])
        txt = format_discover_text(disc)
        self.assertIn("Gemini 4 Neon (XHigh)", txt)
        self.assertIn("gpt-6.2-astra", txt)

        # Re-running init --apply automatically wires Codex + Gemini + Antigravity without touching Claude!
        wired_new = init_agent_integrations(repo_root=repo, home=home, env={"ANTIGRAVITY_AGENT": "1"}, path_env="", scope="both", apply=True)
        self.assertTrue((repo / ".codex" / "hooks.json").is_file())
        self.assertTrue((repo / ".gemini" / "settings.json").is_file())
        self.assertTrue((home / ".codex" / "hooks.json").is_file())
        self.assertTrue((home / ".codex" / "AGENTS.md").is_file())
        self.assertTrue((home / ".gemini" / "GEMINI.md").is_file())

        g_gem = json.loads((home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(len(g_gem["hooks"]["BeforeAgent"]), 1)
        self.assertEqual(len(g_gem["hooks"]["BeforeTool"]), 1)

        # After wiring, zero unwired installed agents remain!
        disc_after = discover_agents(repo_root=repo, home=home, env={"ANTIGRAVITY_AGENT": "1"}, path_env="")
        self.assertEqual(disc_after["unwired_installed_agents"], [])

        # Security: malformed markers & symlinked AGENTS.md refused cleanly
        bad_md = self.tmp / "bad-AGENTS.md"
        bad_md.write_text("<!-- wisemem:end -->\n<!-- wisemem:start -->\n", encoding="utf-8")
        with self.assertRaisesRegex(sim.SimError, "inverted"):
            write_agents_md(bad_md, build_agents_md_block())

        sym_md = self.tmp / "sym-AGENTS.md"
        os.symlink(repo / "AGENTS.md", sym_md)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            write_agents_md(sym_md, build_agents_md_block())

    def test_cli_session_start_gemini_fail_open_and_record_go_test(self) -> None:
        store = self.tmp / "corrupt-store"
        store.mkdir()
        (store / "garbage.txt").write_text("bad\n", encoding="utf-8")

        # Gemini hook output on --fail-open MUST emit valid JSON `{}` even on corrupt store or deeply nested stdin!
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = agent_cli.main(["--store", str(store), "session-start", "--output", "gemini-hook-json", "--fail-open"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue()), {})
        self.assertIn("garbage.txt", err.getvalue())

        orig_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO("[" * 2000 + "]" * 2000)
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                rc_deep = agent_cli.main(["--store", str(store), "pre-edit", "--output", "gemini-hook-json", "--fail-open"])
        finally:
            sys.stdin = orig_stdin
        self.assertEqual(rc_deep, 0)
        self.assertEqual(json.loads(out.getvalue()), {})

        # `wisemem-agent record --format go-test` auto-stamps model/harness via --model/--harness
        go_store = self.tmp / "go-store"
        att = sim.predict(go_store, problem="go-auto", what="Fix race", files=["pkg/a.go"], predicted=["example/p::TestA"])
        b_go = self.tmp / "base.jsonl"
        a_go = self.tmp / "after.jsonl"
        b_go.write_text(
            "\n".join([
                json.dumps({"Action": "start", "Package": "example/p"}),
                json.dumps({"Action": "run", "Package": "example/p", "Test": "TestA"}),
                json.dumps({"Action": "fail", "Package": "example/p", "Test": "TestA"}),
                json.dumps({"Action": "fail", "Package": "example/p"}),
            ]) + "\n",
            encoding="utf-8",
        )
        a_go.write_text(
            "\n".join([
                json.dumps({"Action": "start", "Package": "example/p"}),
                json.dumps({"Action": "run", "Package": "example/p", "Test": "TestA"}),
                json.dumps({"Action": "pass", "Package": "example/p", "Test": "TestA"}),
                json.dumps({"Action": "pass", "Package": "example/p"}),
            ]) + "\n",
            encoding="utf-8",
        )
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = agent_cli.main([
                "--store", str(go_store), "record", att["id"],
                "--results", str(a_go), "--baseline", str(b_go),
                "--format", "go-test", "--kept", "--note", "fixed race",
                "--metric", "latency_ms=10", "--baseline-metric", "latency_ms=20",
                "--model", "Gemini 4 Neon (XHigh)", "--harness", "antigravity", "--no-home-config",
                "--output", "json",
            ])
        self.assertEqual(rc, 0, err.getvalue())
        res = json.loads(out.getvalue())
        self.assertEqual(res["attempt"]["measured"]["setting"]["labels"]["model"], "Gemini 4 Neon (XHigh)")
        self.assertEqual(res["attempt"]["measured"]["setting"]["labels"]["harness"], "antigravity")
        self.assertEqual(res["attempt"]["measured"]["metrics"]["latency_ms"], {"before": 20.0, "after": 10.0})

        # Converted go-test results MUST preserve old source mtime (never fabricating fresh temp-file time!)
        os.utime(a_go, (1600000000, 1600000000))  # 2020-09-13T12:26:40Z
        att_old_go = sim.predict(go_store, problem="go-old-mtime", what="Old go results", files=["pkg/a.go"], predicted=["example/p::TestA"])
        rec_old_go = record_measurement(
            go_store, att_old_go["id"], results=a_go, baseline=b_go, fmt="go-test",
            kept=True, model_override="Gemini 4 Neon (XHigh)", harness_override="antigravity", allow_home_config=False,
        )
        self.assertTrue(rec_old_go["attempt"]["measured"]["prediction_written_after_results"])
        self.assertEqual(rec_old_go["attempt"]["measured"]["results_time"], "2020-09-13T12:26:40Z")
        self.assertEqual(rec_old_go["attempt"]["measured"]["results_time_from"], "file")

        # `hook-config --target all` produces every target cleanly
        all_cfg = build_hook_config(target="all", store="sim-log")
        self.assertEqual(set(all_cfg.keys()), {"claude-code", "codex", "codex-hooks", "gemini", "agents-md", "skill-md"})


if __name__ == "__main__":
    unittest.main()
