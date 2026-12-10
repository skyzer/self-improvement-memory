"""Tests for v0.6.0 features: Day-1 read-only `wisemem scan` and `go-test` / `node-test` converters."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import wisemem as sim  # noqa: E402
from wisemem import cli as core_cli  # noqa: E402
from wisemem_cloud import converters  # noqa: E402


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=Test", *args],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class V060ScanAndConvertersTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def test_scan_repo_hotspots_reverts_model_churn_runners_and_escaping(self) -> None:
        repo = self.tmp / "demo-repo"
        repo.mkdir()
        _git(repo, "init", "-q")

        (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n", encoding="utf-8")
        (repo / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
        (repo / "package.json").write_text(
            json.dumps({"devDependencies": {"vitest": "^2.0.0"}, "scripts": {"test": "node --test"}}),
            encoding="utf-8",
        )
        (repo / "src").mkdir()
        (repo / "src" / "retry.py").write_text("v = 0\n", encoding="utf-8")
        (repo / "prompts").mkdir()
        (repo / "prompts" / "system.md").write_text("be concise\n", encoding="utf-8")
        (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "initial commit")

        # 2 fix commits + 1 hostile revert commit on src/retry.py (plus lockfile noise)
        (repo / "src" / "retry.py").write_text("v = 1\n", encoding="utf-8")
        (repo / "package-lock.json").write_text('{"a": 1}\n', encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "fix: retry 502 on partner gateway")

        (repo / "src" / "retry.py").write_text("v = 0\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", 'Revert "fix: retry 502 <script>alert(1)</script> @everyone | `x`"')

        (repo / "src" / "retry.py").write_text("v = 2\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "fix: guard non-idempotent gateway regression")

        # Model / prompt churn commit
        (repo / "prompts" / "system.md").write_text("switch to claude-opus-4\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "chore: switch model_id to gpt-5 and tune system prompt")

        report = sim.scan_repo(repo, max_commits=50, top=5)
        self.assertEqual(report["schema"], sim.SCAN_SCHEMA)
        self.assertTrue(report["read_only"])
        self.assertEqual(report["window"]["commits_scanned"], 5)
        self.assertEqual(report["counts"]["revert_commits"], 1)
        self.assertEqual(report["counts"]["fix_commits"], 3)
        self.assertEqual(report["counts"]["model_or_prompt_commits"], 2)  # initial touched prompts/system.md + chore commit
        self.assertEqual(report["detected_runners"], ["vitest", "node-test", "go-test", "pytest"])

        # Lockfile must be excluded from hotspots; src/retry.py must rank #1
        hotspot_files = [h["file"] for h in report["hotspots"]]
        self.assertNotIn("package-lock.json", hotspot_files)
        self.assertEqual(hotspot_files[0], "src/retry.py")
        self.assertEqual(report["hotspots"][0]["revert_commits"], 1)
        self.assertEqual(report["hotspots"][0]["fix_commits"], 3)

        # CLI text, markdown, json + hostile markdown escaping
        md = sim.format_scan_markdown(report)
        self.assertNotIn("<script>", md)
        self.assertNotIn("@everyone", md)
        txt = sim.format_scan_text(report)
        self.assertIn("src/retry.py", txt)
        self.assertIn("vitest", txt)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = core_cli.main(["scan", "--repo", str(repo), "--output", "json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["schema"], sim.SCAN_SCHEMA)

        # Go & Node next_steps must preserve output even when tests exit non-zero (no `&&` short-circuit).
        go_repo = self.tmp / "go-only-repo"
        go_repo.mkdir()
        _git(go_repo, "init", "-q")
        (go_repo / "go.mod").write_text("module example.com/g\n", encoding="utf-8")
        _git(go_repo, "add", ".")
        _git(go_repo, "commit", "-q", "-m", "init")
        go_scan = sim.scan_repo(go_repo)
        self.assertEqual(go_scan["detected_runners"], ["go-test"])
        self.assertFalse(any("&& wisemem-convert" in s for s in go_scan["next_steps"]))

        node_repo = self.tmp / "node-only-repo"
        node_repo.mkdir()
        _git(node_repo, "init", "-q")
        (node_repo / "package.json").write_text(json.dumps({"scripts": {"test": "node --test"}}), encoding="utf-8")
        _git(node_repo, "add", ".")
        _git(node_repo, "commit", "-q", "-m", "init")
        node_scan = sim.scan_repo(node_repo)
        self.assertEqual(node_scan["detected_runners"], ["node-test"])
        self.assertFalse(any("&& wisemem-convert" in s for s in node_scan["next_steps"]))

        # Empty git repo without HEAD succeeds cleanly with 0 commits scanned
        empty_repo = self.tmp / "empty-repo"
        empty_repo.mkdir()
        _git(empty_repo, "init", "-q")
        empty_report = sim.scan_repo(empty_repo)
        self.assertEqual(empty_report["window"]["commits_scanned"], 0)
        self.assertEqual(empty_report["hotspots"], [])

        # Symlinked repo path, symlinked .git, subdirectory, & non-git dir refused cleanly
        link_repo = self.tmp / "link-repo"
        os.symlink(repo, link_repo)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.scan_repo(link_repo)
        sub_dir = repo / "src"
        with self.assertRaisesRegex(sim.SimError, "repository root"):
            sim.scan_repo(sub_dir)
        sym_git_repo = self.tmp / "sym-git-repo"
        sym_git_repo.mkdir()
        os.symlink(repo / ".git", sym_git_repo / ".git")
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.scan_repo(sym_git_repo)
        non_git = self.tmp / "not-a-repo"
        non_git.mkdir()
        with self.assertRaises(sim.SimError):
            sim.scan_repo(non_git)

        # Poisoned external Git environment / global config must be ignored completely
        bad_cfg = self.tmp / "poison.gitconfig"
        bad_cfg.write_text("[invalid\n", encoding="utf-8")
        old_env = {k: os.environ.get(k) for k in ("GIT_CONFIG_GLOBAL", "GIT_DIR", "GIT_WORK_TREE")}
        try:
            os.environ["GIT_CONFIG_GLOBAL"] = str(bad_cfg)
            os.environ["GIT_DIR"] = str(self.tmp / "does-not-exist")
            os.environ["GIT_WORK_TREE"] = str(self.tmp / "does-not-exist")
            isolated = sim.scan_repo(repo, max_commits=50, top=5)
            self.assertEqual(isolated["window"]["commits_scanned"], 5)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # Linked worktree (.git file), external alternates, and [include] in .git/config refused cleanly
        wt_repo = self.tmp / "linked-wt"
        wt_repo.mkdir()
        (wt_repo / ".git").write_text(f"gitdir: {repo / '.git'}\n", encoding="utf-8")
        with self.assertRaisesRegex(sim.SimError, "linked worktree"):
            sim.scan_repo(wt_repo)

        alt_repo = self.tmp / "alt-repo"
        alt_repo.mkdir()
        _git(alt_repo, "init", "-q")
        (alt_repo / ".git" / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (alt_repo / ".git" / "objects" / "info" / "alternates").write_text(str(repo / ".git" / "objects") + "\n", encoding="utf-8")
        with self.assertRaisesRegex(sim.SimError, "alternates"):
            sim.scan_repo(alt_repo)

        inc_repo = self.tmp / "inc-repo"
        inc_repo.mkdir()
        _git(inc_repo, "init", "-q")
        with (inc_repo / ".git" / "config").open("a", encoding="utf-8") as fh:
            fh.write("\n[include]\n\tpath = /etc/gitconfig\n")
        with self.assertRaisesRegex(sim.SimError, "include"):
            sim.scan_repo(inc_repo)

        # Nested symlink inside .git/objects/pack must also be refused before invoking Git
        nested_sym_repo = self.tmp / "nested-sym-repo"
        nested_sym_repo.mkdir()
        _git(nested_sym_repo, "init", "-q")
        pack_dir = nested_sym_repo / ".git" / "objects" / "pack"
        if pack_dir.exists():
            pack_dir.rmdir()
        os.symlink(repo / ".git" / "objects" / "pack", pack_dir)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.scan_repo(nested_sym_repo)

    def test_go_test_converter_single_flaky_and_package_failures(self) -> None:
        baseline_raw = "\n".join([
            json.dumps({"Action": "start", "Package": "example.com/p"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestA"}),
            json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestA"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestSkipped"}),
            json.dumps({"Action": "skip", "Package": "example.com/p", "Test": "TestSkipped"}),
            json.dumps({"Action": "pass", "Package": "example.com/p"}),
            json.dumps({"Action": "start", "Package": "example.com/race"}),
            json.dumps({"Action": "run", "Package": "example.com/race", "Test": "TestOk"}),
            json.dumps({"Action": "pass", "Package": "example.com/race", "Test": "TestOk"}),
            json.dumps({"Action": "pass", "Package": "example.com/race"}),
            json.dumps({"Action": "start", "Package": "example.com/broken"}),
            json.dumps({"Action": "pass", "Package": "example.com/broken"}),
        ]) + "\n"
        candidate_raw = "\n".join([
            json.dumps({"Action": "start", "Package": "example.com/p"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestA"}),
            json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestA"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "fail", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestFlaky"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestSkipped"}),
            json.dumps({"Action": "skip", "Package": "example.com/p", "Test": "TestSkipped"}),
            json.dumps({"Action": "fail", "Package": "example.com/p"}),
            # Package where individual test passed but TestMain/race failed -> comparable with healthy baseline!
            json.dumps({"Action": "start", "Package": "example.com/race"}),
            json.dumps({"Action": "run", "Package": "example.com/race", "Test": "TestOk"}),
            json.dumps({"Action": "pass", "Package": "example.com/race", "Test": "TestOk"}),
            json.dumps({"Action": "fail", "Package": "example.com/race"}),
            # Build-only package failure (Go 1.24+ build-fail + fail without start)
            json.dumps({"Action": "build-fail", "ImportPath": "example.com/broken"}),
            json.dumps({"Action": "fail", "Package": "example.com/broken", "FailedBuild": "example.com/broken"}),
        ]) + "\n"
        b_in = self.tmp / "go-base.jsonl"
        c_in = self.tmp / "go-cand.jsonl"
        b_out = self.tmp / "go-base.eval.json"
        c_out = self.tmp / "go-cand.eval.json"
        b_in.write_text(baseline_raw, encoding="utf-8")
        c_in.write_text(candidate_raw, encoding="utf-8")

        converters.convert_file(
            fmt="go-test", input_path=b_in, output_path=b_out,
            evaluator_id="go-test", benchmark_id="backend", measured_at="2026-12-10T01:00:00Z",
        )
        summary = converters.convert_file(
            fmt="go-test", input_path=c_in, output_path=c_out,
            evaluator_id="go-test", benchmark_id="backend", measured_at="2026-12-10T01:05:00Z",
        )
        # Always emits stable package-level cases + individual tests (3 packages + 4 tests = 7 cases)
        self.assertEqual(summary["cases_count"], 7)
        doc = json.loads(c_out.read_text(encoding="utf-8"))
        self.assertEqual(doc["cases"], {
            "example.com/p": "fail",
            "example.com/p::TestA": "pass",
            "example.com/p::TestFlaky": "fail",
            "example.com/p::TestSkipped": "skip",
            "example.com/race": "fail",
            "example.com/race::TestOk": "pass",
            "example.com/broken": "fail",
        })
        self.assertEqual(doc["detail"], {"example.com/p::TestFlaky": "2/3"})

        # Comparable pair detects the package-level TestMain/race regression cleanly!
        store = self.tmp / "go-store"
        att = sim.predict(store, problem="go-fix", what="Tweak pkg", files=["a.go"], predicted=["example.com/p::TestA"])
        measured = sim.measure(store, att["id"], reading=sim.read_eval_json(c_out, b_out), kept=False)
        reg_ids = {item["id"] for item in measured["measured"]["regressed"]}
        self.assertIn("example.com/race", reg_ids)
        self.assertIn("example.com/p::TestFlaky", reg_ids)

        # Incomplete streams (missing terminal package event, unfinished test run, build-fail without package fail) rejected
        for label, bad_lines in [
            ("missing_pkg_terminal", [json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestA"})]),
            ("unfinished_run", [
                json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestCrash"}),
                json.dumps({"Action": "pass", "Package": "example.com/p"}),
            ]),
            ("build_fail_no_pkg_fail", [
                json.dumps({"Action": "build-fail", "ImportPath": "example.com/broken"}),
                json.dumps({"Action": "pass", "Package": "example.com/ok"}),
            ]),
            ("build_fail_masked_by_other_pkg_fail", [
                json.dumps({"Action": "build-fail", "ImportPath": "example.com/broken"}),
                json.dumps({"Action": "fail", "Package": "example.com/other"}),
            ]),
            ("truncated_second_start", [
                json.dumps({"Action": "start", "Package": "example.com/p"}),
                json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestA"}),
                json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestA"}),
                json.dumps({"Action": "pass", "Package": "example.com/p"}),
                json.dumps({"Action": "start", "Package": "example.com/p"}),
            ]),
            ("overlapping_starts", [
                json.dumps({"Action": "start", "Package": "example.com/p"}),
                json.dumps({"Action": "pass", "Package": "example.com/p"}),
                json.dumps({"Action": "start", "Package": "example.com/p"}),
                json.dumps({"Action": "start", "Package": "example.com/p"}),
                json.dumps({"Action": "pass", "Package": "example.com/p"}),
            ]),
            ("truncated_missing_test_run", [
                json.dumps({"Action": "start", "Package": "example.com/p"}),
                json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestOrphan"}),
                json.dumps({"Action": "pass", "Package": "example.com/p"}),
            ]),
            ("bare_pkg_pass_without_start", [
                json.dumps({"Action": "pass", "Package": "example.com/p"}),
            ]),
            ("output_and_pass_without_start", [
                json.dumps({"Action": "output", "Package": "example.com/p", "Output": "PASS\n"}),
                json.dumps({"Action": "pass", "Package": "example.com/p"}),
            ]),
            ("bare_pkg_fail_without_start_or_build_fail", [
                json.dumps({"Action": "fail", "Package": "example.com/p"}),
            ]),
        ]:
            bf = self.tmp / f"{label}.jsonl"
            bf.write_text("\n".join(bad_lines) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(sim.SimError, "incomplete go-test stream"):
                converters.convert_file(
                    fmt="go-test", input_path=bf, output_path=self.tmp / f"{label}.eval.json",
                    evaluator_id="go-test", benchmark_id="backend",
                )

        # Contradictory passing package with a failed test must be rejected
        bad_go_pass = self.tmp / "contradict-go-pass.jsonl"
        bad_go_pass.write_text("\n".join([
            json.dumps({"Action": "start", "Package": "example.com/p"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestBad"}),
            json.dumps({"Action": "fail", "Package": "example.com/p", "Test": "TestBad"}),
            json.dumps({"Action": "pass", "Package": "example.com/p"}),
        ]) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(sim.SimError, "inconsistent go-test stream"):
            converters.convert_file(
                fmt="go-test", input_path=bad_go_pass, output_path=self.tmp / "contradict-go-pass.eval.json",
                evaluator_id="go-test", benchmark_id="backend",
            )

        # Dependency build-fail accounted for by FailedBuild on terminal package fail succeeds cleanly
        dep_bf = self.tmp / "dep-build-fail.jsonl"
        dep_bf.write_text("\n".join([
            json.dumps({"Action": "build-fail", "ImportPath": "example.com/dep"}),
            json.dumps({"Action": "fail", "Package": "example.com/app", "FailedBuild": "example.com/dep"}),
        ]) + "\n", encoding="utf-8")
        dep_out = self.tmp / "dep-build-fail.eval.json"
        converters.convert_file(
            fmt="go-test", input_path=dep_bf, output_path=dep_out,
            evaluator_id="go-test", benchmark_id="backend",
        )
        self.assertEqual(json.loads(dep_out.read_text(encoding="utf-8"))["cases"], {"example.com/app": "fail"})

        # Invalid JSON line refused
        bad = self.tmp / "bad-go.jsonl"
        bad.write_text("not json\n", encoding="utf-8")
        with self.assertRaisesRegex(sim.SimError, "invalid JSON"):
            converters.convert_file(
                fmt="go-test",
                input_path=bad,
                output_path=self.tmp / "bad-go.eval.json",
                evaluator_id="go-test",
                benchmark_id="backend",
            )

    def test_node_test_tap_converter_nested_yaml_skip_bailout_and_roundtrip(self) -> None:
        tap_before = """TAP version 13
# Subtest: flat pass
ok 1 - flat pass
  ---
  duration_ms: 0.3
  error: |-
    ok 99 - spoofed inside yaml diagnostic must be ignored
  ...
# Subtest: flat skip
ok 2 - flat skip # SKIP not yet
  ---
  duration_ms: 0.1
  ...
# Subtest: group
    # Subtest: child ok
    ok 1 - child ok
      ---
      duration_ms: 0.1
      ...
    # Subtest: child fail
    not ok 2 - child fail
      ---
      duration_ms: 0.2
      ...
    1..2
not ok 3 - group
  ---
  failureType: 'subtestsFailed'
  ...
# Subtest: teardown_boom
    # Subtest: inner ok
    ok 1 - inner ok
    1..1
not ok 4 - teardown_boom
1..4
"""
        tap_after = tap_before.replace("not ok 2 - child fail", "ok 2 - child fail").replace("not ok 3 - group", "ok 3 - group")

        b_in = self.tmp / "before.tap"
        a_in = self.tmp / "after.tap"
        b_out = self.tmp / "before.eval.json"
        a_out = self.tmp / "after.eval.json"
        b_in.write_text(tap_before, encoding="utf-8")
        a_in.write_text(tap_after, encoding="utf-8")

        converters.convert_file(
            fmt="node-test",
            input_path=b_in,
            output_path=b_out,
            evaluator_id="node-test",
            benchmark_id="frontend",
            measured_at="2026-12-10T01:00:00Z",
        )
        converters.convert_file(
            fmt="node-test",
            input_path=a_in,
            output_path=a_out,
            evaluator_id="node-test",
            benchmark_id="frontend",
            measured_at="2026-12-10T01:05:00Z",
        )
        b_doc = json.loads(b_out.read_text(encoding="utf-8"))
        self.assertEqual(b_doc["cases"], {
            "flat pass": "pass",
            "flat skip": "skip",
            "group": "fail",
            "group :: child ok": "pass",
            "group :: child fail": "fail",
            "teardown_boom :: inner ok": "pass",
            "teardown_boom": "fail",
        })

        # Direct round-trip into wisemem.measure (including parent-only teardown regression comparability)!
        store = self.tmp / "store"
        att = sim.predict(store, problem="node-fix", what="Fix child", files=["a.mjs"], predicted=["group :: child fail"])
        reading = sim.read_eval_json(a_out, b_out)
        measured = sim.measure(store, att["id"], reading=reading, kept=True)
        self.assertEqual([item["id"] for item in measured["measured"]["fixed"]], ["group :: child fail"])
        self.assertEqual(measured["measured"]["regressed"], [])

        # Healthy passing parent vs failing parent teardown share identical case sets and report regression
        healthy_tap = "TAP version 13\n# Subtest: group\n    # Subtest: child\n    ok 1 - child\n    1..1\nok 1 - group\n1..1\n"
        broken_parent_tap = healthy_tap.replace("ok 1 - group", "not ok 1 - group")
        hb, ha = self.tmp / "hp-b.tap", self.tmp / "hp-a.tap"
        hbo, hao = self.tmp / "hp-b.eval.json", self.tmp / "hp-a.eval.json"
        hb.write_text(healthy_tap, encoding="utf-8")
        ha.write_text(broken_parent_tap, encoding="utf-8")
        converters.convert_file(fmt="node-test", input_path=hb, output_path=hbo, evaluator_id="node-test", benchmark_id="fe", measured_at="2026-12-10T01:00:00Z")
        converters.convert_file(fmt="node-test", input_path=ha, output_path=hao, evaluator_id="node-test", benchmark_id="fe", measured_at="2026-12-10T01:05:00Z")
        att2 = sim.predict(store, problem="teardown-reg", what="Change teardown", files=["a.mjs"], predicted=["group :: child"])
        m2 = sim.measure(store, att2["id"], reading=sim.read_eval_json(hao, hbo), kept=False)
        self.assertEqual([item["id"] for item in m2["measured"]["regressed"]], ["group"])

        # Bail out! must be refused
        bail = self.tmp / "bail.tap"
        bail.write_text("TAP version 13\nok 1 - a\nBail out! crashed\n", encoding="utf-8")
        with self.assertRaisesRegex(sim.SimError, "bailed out"):
            converters.convert_file(
                fmt="node-test",
                input_path=bail,
                output_path=self.tmp / "bail.eval.json",
                evaluator_id="node-test",
                benchmark_id="frontend",
            )

        # Incomplete / truncated TAP streams must all be refused cleanly
        for label, bad_tap in [
            ("plan_mismatch", "TAP version 13\nok 1 - a\n1..2\n"),
            ("missing_plan", "TAP version 13\nok 1 - a\n"),
            ("unclosed_yaml", "TAP version 13\nok 1 - a\n  ---\n  duration_ms: 1.0\n"),
            ("unclosed_subtest", "TAP version 13\n# Subtest: g\n    ok 1 - c\n    1..1\n1..1\n"),
            ("subtest_plan_mismatch", "TAP version 13\n# Subtest: g\n    ok 1 - c\n    1..2\nok 1 - g\n1..1\n"),
        ]:
            bf = self.tmp / f"{label}.tap"
            bf.write_text(bad_tap, encoding="utf-8")
            with self.assertRaisesRegex(sim.SimError, "incomplete TAP"):
                converters.convert_file(
                    fmt="node-test",
                    input_path=bf,
                    output_path=self.tmp / f"{label}.eval.json",
                    evaluator_id="node-test",
                    benchmark_id="frontend",
                )

        # Contradictory passing parent with a failed child subtest must be rejected
        contradict = self.tmp / "contradict.tap"
        contradict.write_text(
            "TAP version 13\n# Subtest: g\n    # Subtest: c\n    not ok 1 - c\n    1..1\nok 1 - g\n1..1\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(sim.SimError, "inconsistent TAP"):
            converters.convert_file(
                fmt="node-test",
                input_path=contradict,
                output_path=self.tmp / "contradict.eval.json",
                evaluator_id="node-test",
                benchmark_id="frontend",
            )

    def test_real_oss_bench_vitest_json_distinguishes_runner_errors_from_regressions(self) -> None:
        import importlib.util

        bench_path = ROOT / "benchmarks" / "run_real_oss_bench.py"
        spec = importlib.util.spec_from_file_location("run_real_oss_bench_testmod", bench_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["run_real_oss_bench_testmod"] = mod
        self.addCleanup(sys.modules.pop, "run_real_oss_bench_testmod", None)
        spec.loader.exec_module(mod)

        def _vitest_doc(**overrides):
            base = {
                "success": True,
                "numTotalTestSuites": 1,
                "numPassedTestSuites": 1,
                "numFailedTestSuites": 0,
                "numTotalTests": 2,
                "numPassedTests": 2,
                "numFailedTests": 0,
                "numPendingTests": 0,
                "numTodoTests": 0,
            }
            base.update(overrides)
            return base

        # Missing report file -> runner error, NOT a test regression
        ok, err = mod._parse_vitest_json_result(self.tmp / "missing.json", returncode=1, expected_min_tests=2)
        self.assertIsNone(ok)
        self.assertEqual(err, "vitest_no_report_rc1")

        # Missing required completeness/suite counts -> runner error, NOT accepted as complete
        sparse_f = self.tmp / "sparse.json"
        sparse_f.write_text(json.dumps({"success": True, "numTotalTests": 2, "numPassedTests": 2, "numFailedTests": 0}), encoding="utf-8")
        ok, err = mod._parse_vitest_json_result(sparse_f, returncode=0, expected_min_tests=2)
        self.assertIsNone(ok)
        self.assertEqual(err, "vitest_json_missing_counts")

        # Zero tests executed (syntax/config crash) -> runner error, NOT a test regression
        zero_f = self.tmp / "zero.json"
        zero_f.write_text(json.dumps(_vitest_doc(success=False, numTotalTests=0, numPassedTests=0, numFailedTests=0)), encoding="utf-8")
        ok, err = mod._parse_vitest_json_result(zero_f, returncode=1, expected_min_tests=2)
        self.assertIsNone(ok)
        self.assertIn("vitest_incomplete_suite", err or "")

        # Partial suite (10 total, only 2 executed including 1 fail) -> runner error, NOT regression
        partial_f = self.tmp / "partial.json"
        partial_f.write_text(json.dumps(_vitest_doc(success=False, numTotalTests=10, numPassedTests=1, numFailedTests=1, numPassedTestSuites=0, numFailedTestSuites=1)), encoding="utf-8")
        ok, err = mod._parse_vitest_json_result(partial_f, returncode=1, expected_min_tests=2)
        self.assertIsNone(ok)
        self.assertIn("vitest_incomplete_suite", err or "")

        # Abnormal exit (137 / SIGKILL) with stale report -> runner error, NOT regression
        fail_f = self.tmp / "fail.json"
        fail_f.write_text(json.dumps(_vitest_doc(success=False, numTotalTests=2, numPassedTests=0, numFailedTests=2, numPassedTestSuites=0, numFailedTestSuites=1)), encoding="utf-8")
        ok, err = mod._parse_vitest_json_result(fail_f, returncode=137, expected_min_tests=2)
        self.assertIsNone(ok)
        self.assertEqual(err, "vitest_abnormal_exit_rc137")

        # Contradictory suite results must be rejected as runner errors
        bad_pass_suite = self.tmp / "bad-pass-suite.json"
        bad_pass_suite.write_text(
            json.dumps(_vitest_doc(success=True, numPassedTests=2, numFailedTests=0, numPassedTestSuites=0, numFailedTestSuites=1)),
            encoding="utf-8",
        )
        ok, err = mod._parse_vitest_json_result(bad_pass_suite, returncode=0, expected_min_tests=2)
        self.assertIsNone(ok)
        self.assertIn("vitest_runner_error", err or "")

        bad_fail_suite = self.tmp / "bad-fail-suite.json"
        bad_fail_suite.write_text(
            json.dumps(_vitest_doc(success=False, numPassedTests=1, numFailedTests=1, numPassedTestSuites=1, numFailedTestSuites=0)),
            encoding="utf-8",
        )
        ok, err = mod._parse_vitest_json_result(bad_fail_suite, returncode=1, expected_min_tests=2)
        self.assertIsNone(ok)
        self.assertIn("vitest_runner_error", err or "")

        # Real failing tests (rc=1, all 2 tests & 1 suite completed) -> (False, None)
        self.assertEqual(mod._parse_vitest_json_result(fail_f, returncode=1, expected_min_tests=2), (False, None))

        # Real passing tests -> (True, None)
        pass_f = self.tmp / "pass.json"
        pass_f.write_text(json.dumps(_vitest_doc()), encoding="utf-8")
        self.assertEqual(mod._parse_vitest_json_result(pass_f, returncode=0, expected_min_tests=2), (True, None))

        # Isolated OpenClaw copy helper neutralizes core.worktree and GIT_DIR/GIT_WORK_TREE overrides
        src_dir = self.tmp / "oc-src"
        src_dir.mkdir()
        _git(src_dir, "init", "-q")
        (src_dir / "keep.txt").write_text("committed\n", encoding="utf-8")
        _git(src_dir, "add", ".")
        _git(src_dir, "commit", "-q", "-m", "init")
        # Add an uncommitted edit AND a hostile core.worktree pointing back to src_dir
        (src_dir / "keep.txt").write_text("uncommitted user work\n", encoding="utf-8")
        _git(src_dir, "config", "--local", "core.worktree", str(src_dir.resolve()))

        dst_dir = self.tmp / "oc-dst"
        old_git_env = {k: os.environ.get(k) for k in ("GIT_DIR", "GIT_WORK_TREE")}
        try:
            os.environ["GIT_DIR"] = str((src_dir / ".git").resolve())
            os.environ["GIT_WORK_TREE"] = str(src_dir.resolve())
            git_env = mod._prepare_isolated_openclaw_copy(src_dir, dst_dir)
            subprocess.run(["git", "-C", str(dst_dir), "reset", "--hard", "-q", "HEAD"], env=git_env, check=True)
        finally:
            for k, v in old_git_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        # Source checkout's uncommitted edit must remain 100% intact while dst_dir was cleanly reset!
        self.assertEqual((src_dir / "keep.txt").read_text(encoding="utf-8"), "uncommitted user work\n")
        self.assertEqual((dst_dir / "keep.txt").read_text(encoding="utf-8"), "committed\n")

        # External commondir and nested metadata symlinks in OpenClaw source are rejected before any mutation
        commondir_src = self.tmp / "oc-commondir-src"
        commondir_src.mkdir()
        _git(commondir_src, "init", "-q")
        (commondir_src / ".git" / "commondir").write_text(str(src_dir / ".git") + "\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "commondir"):
            mod._prepare_isolated_openclaw_copy(commondir_src, self.tmp / "oc-commondir-dst")

        sym_src = self.tmp / "oc-sym-src"
        sym_src.mkdir()
        _git(sym_src, "init", "-q")
        sym_pack = sym_src / ".git" / "objects" / "pack"
        if sym_pack.exists():
            sym_pack.rmdir()
        os.symlink(src_dir / ".git" / "objects" / "pack", sym_pack)
        with self.assertRaisesRegex(RuntimeError, "symbolic link"):
            mod._prepare_isolated_openclaw_copy(sym_src, self.tmp / "oc-sym-dst")


if __name__ == "__main__":
    unittest.main()
