"""Tests for v0.3.0 features: why, check, audit, dual CLI, symlinks, Markdown safety and GitHub Action."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import sim_memory as sim  # noqa: E402
from sim_memory import cli  # noqa: E402

BEFORE = {"case_01:guard": "fail", "case_01:latency": "pass", "case_02:guard": "pass", "case_02:language": "skip"}
INSTRUMENT = {"manifest_sha256": "a" * 64, "harness_sha256": "b" * 64}


class BaseFixtureTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.store = self.tmp / "store"

    def document(self, name: str, cases: dict, **overrides) -> Path:
        doc = {
            "schema": sim.EVAL_SCHEMA,
            "evaluator_id": "fixture-eval",
            "benchmark_id": "fixture-pack",
            "instrument": INSTRUMENT,
            "candidate_ref": {"before": "1" * 40, "after": "2" * 40}.get(name, "3" * 40),
            "cases": cases,
        } | overrides
        path = self.tmp / f"{name}.json"
        path.write_text(json.dumps({k: v for k, v in doc.items() if v is not None}), encoding="utf-8")
        return path

    def junit(self, name: str, cases: dict[tuple[str, str], str]) -> Path:
        body = {"pass": "", "fail": "<failure message='boom'/>", "error": "<error message='boom'/>", "skip": "<skipped/>"}
        rows = "".join(
            f"<testcase classname={json.dumps(cls)} name={json.dumps(test)}>{body[status]}</testcase>"
            for (cls, test), status in cases.items()
        )
        path = self.tmp / f"{name}.xml"
        path.write_text(f"<testsuites><testsuite name='fixture'>{rows}</testsuite></testsuites>", encoding="utf-8")
        return path

    def predict(
        self,
        *predicted: str,
        problem: str = "hangup-during-pause",
        what: str = "Wait for sustained silence",
        files: list[str] | None = None,
    ) -> str:
        return sim.predict(
            self.store,
            problem=problem,
            what=what,
            files=["src/agent.py"] if files is None else files,
            predicted=predicted,
        )["id"]

    def measure(self, attempt: str, after: dict, *, kept: bool, before: dict = BEFORE, note: str = "", **overrides) -> dict:
        reading = sim.read_eval_json(self.document("after", after, **overrides), self.document("before", before))
        return sim.measure(self.store, attempt, reading=reading, kept=kept, note=note)

    def run_cli(self, *arguments: str, prog: str | None = None) -> tuple[int, str, str]:
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--store", str(self.store), *arguments], prog=prog)
        return code, out.getvalue(), err.getvalue()


class WhyCommandTest(BaseFixtureTest):
    def test_why_requires_selector_and_validates_before_store_access(self) -> None:
        # Poison the store with a stray file; selector validation must fail first.
        self.store.mkdir()
        (self.store / "stray.txt").write_text("bad", encoding="utf-8")
        for args, pattern in (
            (("why",), "give at least one"),
            (("why", "--file", "../escape.py"), "inside the repository"),
            (("why", "--case", " padded "), "not a case name"),
            (("why", "--problem", "Bad Slug"), "short slug"),
            (("why", "--file", "src/agent.py", "--problem", ""), "short slug"),
        ):
            with self.subTest(args):
                code, out, err = self.run_cli(*args)
                self.assertEqual((code, out), (2, ""))
                self.assertRegex(err, pattern)

    def test_why_empty_store_and_no_matches_succeed_with_closed_schema(self) -> None:
        code, out, err = self.run_cli("why", "--file", "src/agent.py", "--output", "json")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(
            set(payload),
            {"schema", "query", "total_attempts_in_store", "matched_count", "kept", "dropped", "unmeasured"},
        )
        self.assertEqual(payload["schema"], sim.WHY_SCHEMA)
        self.assertEqual(payload["query"], {"problem": None, "files": ["src/agent.py"], "cases": []})
        self.assertEqual((payload["total_attempts_in_store"], payload["matched_count"]), (0, 0))
        self.assertEqual((payload["kept"], payload["dropped"], payload["unmeasured"]), ([], [], []))

        # Non-empty store with non-matching selector still succeeds cleanly.
        self.predict("case_01:guard")
        code, out, err = self.run_cli("why", "--file", "src/other.py")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("(no matching attempts)", out)

    def test_why_or_matching_buckets_ordering_and_honest_labels(self) -> None:
        kept_id = self.predict("case_01:guard", what="Keep silence guard", files=["src/agent.py"])
        self.measure(kept_id, BEFORE | {"case_01:guard": "pass"}, kept=True, note="fixed hangup")

        dropped_id = self.predict(
            "case_01:guard",
            problem="hangup-during-pause",
            what="Aggressive 10s silence wait",
            files=["src/prompt.py"],
        )
        # Regresses case_02:guard, which is not in predicted!
        self.measure(dropped_id, BEFORE | {"case_02:guard": "fail"}, kept=False, note="broke silent abandon")

        unmeasured_id = self.predict(
            "Header renders::should show the logo",
            problem="header-logo",
            what="Render logo in header",
            files=["src/header.tsx"],
        )

        # Query matching src/agent.py OR regressed case_02:guard OR spaced Unicode/Jest case.
        code, out, err = self.run_cli(
            "why",
            "--file", "src/agent.py",
            "--file", "./src/agent.py",  # deduplicated
            "--case", "case_02:guard",
            "--case", "Header renders::should show the logo",
            "--output", "json",
        )
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["query"]["files"], ["src/agent.py"])
        self.assertEqual(payload["matched_count"], 3)
        self.assertEqual([x["id"] for x in payload["kept"]], [kept_id])
        self.assertEqual([x["id"] for x in payload["dropped"]], [dropped_id])
        self.assertEqual([x["id"] for x in payload["unmeasured"]], [unmeasured_id])
        self.assertEqual(payload["kept"][0]["matched_on"], {"problem": False, "files": ["src/agent.py"], "cases": []})
        self.assertEqual(payload["dropped"][0]["matched_on"], {"problem": False, "files": [], "cases": ["case_02:guard"]})
        self.assertEqual(
            payload["unmeasured"][0]["matched_on"],
            {"problem": False, "files": [], "cases": ["Header renders::should show the logo"]},
        )

        # Text output uses honest author-decision labels and never inflated VERIFIED/ACCEPTED.
        code, text, err = self.run_cli("why", "--file", "src/agent.py", "--case", "case_02:guard")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("## Kept by author (1)", text)
        self.assertIn("## Dropped by author (1)", text)
        self.assertNotIn("VERIFIED", text.upper())
        self.assertNotIn("ACCEPTED", text.upper())
        self.assertNotIn("LOAD-BEARING", text.upper())


class CheckCommandTest(BaseFixtureTest):
    def test_three_evidence_states_and_strict_gate_applicability(self) -> None:
        # 1. Unmeasured attempt: counts are None (never 0), measurement/decision gates exit 2!
        unm = self.predict("case_01:guard")
        code, out, err = self.run_cli("check", unm, "--output", "json")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["schema"], sim.CHECK_SCHEMA)
        self.assertEqual(payload["evidence_state"], "unmeasured")
        self.assertFalse(payload["recorded_in_store"])
        self.assertIsNone(payload["measured"])
        self.assertIsNone(payload["decided"])
        self.assertEqual(payload["summary"]["predicted"], 1)
        for key in ("fixed", "missed", "already_passing", "regressed", "also_improved", "counts"):
            self.assertIsNone(payload["summary"][key])
        for flag in ("kept_without_fix", "has_regressions", "prediction_written_after_results", "uncommitted_edits"):
            self.assertIsNone(payload["flags"][flag])

        # Inapplicable gates on unmeasured attempt MUST exit 2 (never silently pass).
        for flag in ("--fail-on-regression", "--fail-on-missed", "--fail-on-late-prediction", "--fail-on-kept-without-fix"):
            with self.subTest(flag=flag):
                code, out, err = self.run_cli("check", unm, flag, "--output", "json")
                self.assertEqual((code, out), (2, ""))
                self.assertIn(flag, err)

        # --fail-on-unmeasured exits 1 and still emits valid JSON on stdout.
        code, out, err = self.run_cli("check", unm, "--fail-on-unmeasured", "--output", "json")
        self.assertEqual((code, err), (1, ""))
        failed = json.loads(out)
        self.assertFalse(failed["gates"]["passed"])
        self.assertEqual(failed["gates"]["checks"][0]["gate"], "unmeasured")

        # 2. Live state: read-only comparison, attempt stays unmeasured in store, decided is None.
        after = self.document("after", BEFORE | {"case_01:guard": "pass", "case_02:guard": "fail"})
        before = self.document("before", BEFORE)
        code, out, err = self.run_cli(
            "check", unm, "--results", str(after), "--baseline", str(before),
            "--fail-on-regression", "--fail-on-unmeasured", "--output", "json",
        )
        self.assertEqual((code, err), (1, ""))
        live = json.loads(out)
        self.assertEqual(live["evidence_state"], "live")
        self.assertFalse(live["recorded_in_store"])
        self.assertIsNone(live["decided"])
        self.assertIsNone(live["flags"]["kept_without_fix"])
        self.assertEqual(live["summary"]["fixed"], 1)
        self.assertEqual(live["summary"]["regressed"], 1)
        self.assertEqual(len(live["measured"]["results_sha256"]), 64)
        self.assertEqual(len(live["measured"]["baseline_sha256"]), 64)
        # Store was NOT modified!
        self.assertIsNone(sim.load_attempts(self.store)[0]["measured"])

        # --fail-on-kept-without-fix is inapplicable in live state -> exit 2 (before even opening missing files).
        code, out, err = self.run_cli(
            "check", unm, "--results", "missing-a.json", "--baseline", "missing-b.json", "--fail-on-kept-without-fix",
        )
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--fail-on-kept-without-fix", err)

        # 3. Recorded state: kept with 0 fixed triggers --fail-on-kept-without-fix (exit 1).
        self.measure(unm, BEFORE, kept=True, note="kept anyway")
        code, out, err = self.run_cli("check", unm, "--fail-on-kept-without-fix", "--fail-on-missed", "--output", "json")
        self.assertEqual((code, err), (1, ""))
        rec = json.loads(out)
        self.assertEqual(rec["evidence_state"], "recorded")
        self.assertTrue(rec["recorded_in_store"])
        self.assertTrue(rec["flags"]["kept_without_fix"])
        self.assertEqual([c["gate"] for c in rec["gates"]["checks"]], ["kept_without_fix", "missed"])

    def test_check_flag_precedence_and_error_cases(self) -> None:
        att = self.predict("case_01:guard")
        # Unknown attempt rejected before opening missing files.
        code, out, err = self.run_cli("check", "2026-01-01-00000000", "--results", "nope.json", "--baseline", "nope.json")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("no attempt 2026-01-01-00000000", err)

        # One of --results/--baseline without the other.
        for args in (
            ("check", att, "--results", "a.json"),
            ("check", att, "--baseline", "b.json"),
        ):
            code, out, err = self.run_cli(*args)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("must be given together", err)

        # Irrelevant format/metadata flags in recorded mode.
        for args in (
            ("check", att, "--format", "junit"),
            ("check", att, "--benchmark", "unit"),
            ("check", att, "--revision", "abc"),
            ("check", att, "--baseline-revision", "def"),
        ):
            code, out, err = self.run_cli(*args)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("require both --results and --baseline", err)

        # JUnit flags with eval-json in live mode.
        code, out, err = self.run_cli(
            "check", att, "--results", str(self.document("a", BEFORE)), "--baseline", str(self.document("b", BEFORE)),
            "--revision", "abc",
        )
        self.assertEqual((code, out), (2, ""))
        self.assertIn("are for --format junit", err)

        # Live inputs rejected for already-measured attempt BEFORE opening files.
        self.measure(att, BEFORE | {"case_01:guard": "pass"}, kept=True)
        code, out, err = self.run_cli("check", att, "--results", "missing1.json", "--baseline", "missing2.json")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("already measured", err)

    def test_check_timing_gate_equal_and_late_timestamps(self) -> None:
        att = self.predict("case_01:guard")
        predicted_at = sim.load_attempts(self.store)[0]["predicted_at"]

        # Equal timestamp (one-second resolution) is NOT flagged as written after results.
        after_eq = self.document("after-eq", BEFORE | {"case_01:guard": "pass"}, measured_at=predicted_at)
        before = self.document("before", BEFORE)
        code, out, err = self.run_cli(
            "check", att, "--results", str(after_eq), "--baseline", str(before),
            "--fail-on-late-prediction", "--output", "json",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertFalse(json.loads(out)["flags"]["prediction_written_after_results"])

        # Older results timestamp triggers --fail-on-late-prediction (exit 1).
        after_old = self.document("after-old", BEFORE | {"case_01:guard": "pass"}, measured_at="2020-01-01T00:00:00Z")
        code, out, err = self.run_cli(
            "check", att, "--results", str(after_old), "--baseline", str(before),
            "--fail-on-late-prediction", "--output", "json",
        )
        self.assertEqual((code, err), (1, ""))
        self.assertTrue(json.loads(out)["flags"]["prediction_written_after_results"])

    def test_check_related_attempts_chronology_and_junit_custom_rule(self) -> None:
        early = self.predict("case_01:guard", what="Earlier dropped attempt", files=["src/agent.py"])
        p_early = self.store / f"{early}.json"
        rec = json.loads(p_early.read_text(encoding="utf-8")) | {"predicted_at": "2026-01-01T00:00:00Z"}
        p_early.write_text(json.dumps(rec), encoding="utf-8")
        self.measure(early, BEFORE, kept=False, note="didn't help")

        mid = self.predict("case_01:guard", what="Current attempt", files=["src/agent.py"])
        p_mid = self.store / f"{mid}.json"
        rec_mid = json.loads(p_mid.read_text(encoding="utf-8")) | {"predicted_at": "2026-02-01T00:00:00Z"}
        p_mid.write_text(json.dumps(rec_mid), encoding="utf-8")

        later = self.predict("case_02:guard", problem="other-problem", what="Later touching same file", files=["src/agent.py"])
        p_later = self.store / f"{later}.json"
        rec_later = json.loads(p_later.read_text(encoding="utf-8")) | {"predicted_at": "2026-03-01T00:00:00Z"}
        p_later.write_text(json.dumps(rec_later), encoding="utf-8")

        # Live check with custom comparison rule.
        after = self.document(
            "after-custom",
            BEFORE | {"case_01:guard": "pass"},
            comparison={"rule": "strict-rule", "regressed": ["case_02:guard"]},
        )
        before = self.document("before-custom", BEFORE)
        code, out, err = self.run_cli(
            "check", mid, "--results", str(after), "--baseline", str(before),
            "--fail-on-regression", "--output", "json",
        )
        self.assertEqual((code, err), (1, ""))
        payload = json.loads(out)
        self.assertEqual(payload["measured"]["setting"]["comparison_rule"], "strict-rule")
        by_id = {row["id"]: row for row in payload["related_attempts"]}
        self.assertEqual(by_id[early]["chronology"], "earlier")
        self.assertEqual(by_id[early]["decision"], "dropped")
        self.assertEqual(by_id[later]["chronology"], "later")
        self.assertIsNone(by_id[later]["decision"])

        # Tied timestamp must report same_timestamp rather than inventing earlier/later from random IDs.
        tied = self.predict("case_01:guard", what="Same second attempt", files=["src/agent.py"])
        p_tied = self.store / f"{tied}.json"
        p_tied.write_text(json.dumps(json.loads(p_tied.read_text(encoding="utf-8")) | {"predicted_at": "2026-02-01T00:00:00Z"}), encoding="utf-8")
        code, out_t, err_t = self.run_cli("check", mid, "--output", "json")
        self.assertEqual((code, err_t), (0, ""))
        tied_row = {row["id"]: row for row in json.loads(out_t)["related_attempts"]}[tied]
        self.assertEqual(tied_row["chronology"], "same_timestamp")
        code, text_t, _ = self.run_cli("check", mid, "--output", "text")
        self.assertEqual(code, 0)
        self.assertIn("[same timestamp]", text_t)


class AuditCommandTest(BaseFixtureTest):
    def test_audit_empty_store_and_no_reference_reports_unknown_drift(self) -> None:
        code, out, err = self.run_cli("audit", "--output", "json")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["schema"], sim.AUDIT_SCHEMA)
        self.assertIsNone(payload["reference"])
        self.assertIsNone(payload["different_setting"])
        self.assertEqual(payload["flagged_kept"], [])
        self.assertEqual(payload["unmeasured"], [])
        self.assertEqual(payload["dropped_by_problem"], [])

    def test_audit_explicit_reference_separate_namespaces_and_overlapping_lists(self) -> None:
        # Attempt 1: kept with model=model-a in labels, key `k` in instrument, AND 0 fixed (overlaps stale + flagged).
        a1 = self.predict("case_01:guard", what="Old model guard")
        r1 = sim.read_eval_json(
            self.document("a1-after", BEFORE, instrument=INSTRUMENT | {"k": "v1"}, labels={"model": "model-a"}),
            self.document("a1-before", BEFORE, instrument=INSTRUMENT | {"k": "v1"}, labels={"model": "model-a"}),
        )
        sim.measure(self.store, a1, reading=r1, kept=True, note="kept on old model")

        # Attempt 2 (reference): key `k` moved from instrument -> labels, model=model-b, fixed case_01:guard.
        ref = self.predict("case_01:guard", what="Reference on model-b")
        r_ref = sim.read_eval_json(
            self.document("ref-after", BEFORE | {"case_01:guard": "pass"}, instrument=INSTRUMENT, labels={"model": "model-b", "k": "v1"}),
            self.document("ref-before", BEFORE, instrument=INSTRUMENT, labels={"model": "model-b", "k": "v1"}),
        )
        sim.measure(self.store, ref, reading=r_ref, kept=True)

        # Attempt 3: dropped attempt (must NOT appear in different_setting or flagged_kept, only dropped_by_problem).
        dropped = self.predict("case_01:guard", problem="other-bug", what="Dropped experiment")
        self.measure(dropped, BEFORE, kept=False, note="no improvement")

        # Attempt 4: unmeasured (evaluator unknown — always reported even with --evaluator filter).
        unm = self.predict("case_02:guard", problem="open-bug", what="Pending prediction")

        # Attempt 5: different evaluator (junit) — excluded when --evaluator fixture-eval.
        ju = self.predict("t::a", problem="unit-bug", what="Unit fix")
        sim.measure(
            self.store,
            ju,
            reading=sim.read_junit(self.junit("ja", {("t", "a"): "pass"}), self.junit("jb", {("t", "a"): "fail"})),
            kept=True,
        )

        code, out, err = self.run_cli("audit", "--reference", ref, "--evaluator", "fixture-eval", "--output", "json")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["reference"]["id"], ref)
        self.assertEqual(payload["evaluator_filter"], "fixture-eval")
        # a1 appears in BOTH different_setting and flagged_kept!
        self.assertEqual([x["id"] for x in payload["different_setting"]], [a1])
        self.assertEqual([x["id"] for x in payload["flagged_kept"]], [a1])
        # Key `k` moving between instrument and labels is caught in BOTH separate namespaces!
        diff = payload["different_setting"][0]["diff"]
        self.assertEqual(diff["instrument"], {"k": {"actual": "v1", "reference": None}})
        self.assertEqual(
            diff["labels"],
            {"k": {"actual": None, "reference": "v1"}, "model": {"actual": "model-a", "reference": "model-b"}},
        )
        self.assertIsNone(diff["evaluator"])
        self.assertIsNone(diff["benchmark"])
        # Unmeasured reported separately with evaluator: None.
        self.assertEqual([x["id"] for x in payload["unmeasured"]], [unm])
        self.assertIsNone(payload["unmeasured"][0]["evaluator"])
        self.assertEqual(payload["dropped_by_problem"], [{"problem": "other-bug", "dropped_count": 1, "attempt_ids": [dropped]}])

        # Refusals: missing reference, empty reference/evaluator, unmeasured reference, evaluator mismatch.
        for args, pat in (
            (("audit", "--reference", ""), "--reference must name an attempt id"),
            (("audit", "--evaluator", ""), "not a plain identifier"),
            (("audit", "--reference", "2026-01-01-00000000"), "no reference attempt"),
            (("audit", "--reference", unm), "is not measured"),
            (("audit", "--reference", ref, "--evaluator", "junit"), "uses evaluator 'fixture-eval'"),
        ):
            code, out, err = self.run_cli(*args)
            self.assertEqual((code, out), (2, ""))
            self.assertRegex(err, pat)


class SecurityAndCompatibilityTest(BaseFixtureTest):
    def test_symlink_store_and_symlink_entries_are_refused(self) -> None:
        real_dir = self.tmp / "real-store"
        real_dir.mkdir()
        link_store = self.tmp / "link-store"
        link_store.symlink_to(real_dir)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.load_attempts(link_store)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.predict(link_store, problem="hangup-during-pause", what="x", files=[], predicted=["c"])

        # Symlink inside real store directory (even with a valid attempt filename!).
        target = self.tmp / "outside.json"
        target.write_text("{}", encoding="utf-8")
        (real_dir / "2026-01-01-00000001.json").symlink_to(target)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.load_attempts(real_dir)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.why(real_dir, problem="hangup-during-pause")

        # Broken symlink at store path and symlinked parent directories must also be refused.
        broken_store = self.tmp / "broken-store"
        broken_store.symlink_to(self.tmp / "does-not-exist")
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.load_attempts(broken_store)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.predict(broken_store, problem="hangup-during-pause", what="x", files=[], predicted=["c"])

        # Symlinked parent directory (store beneath symlinked ancestor).
        outside_parent = self.tmp / "outside-parent"
        outside_parent.mkdir()
        sym_parent = self.tmp / "sym-parent"
        sym_parent.symlink_to(outside_parent)
        nested_under_sym = sym_parent / "sim-log"
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.load_attempts(nested_under_sym)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.predict(nested_under_sym, problem="hangup-during-pause", what="x", files=[], predicted=["c"])

        # Deterministic TOCTOU swap: replacing the store directory with a symlink fails at _open_dir_chain and leaves outside files intact.
        swap_store = self.tmp / "swap-store"
        swap_id = sim.predict(swap_store, problem="hangup-during-pause", what="x", files=[], predicted=["c"])["id"]
        victim_dir = self.tmp / "victim-dir"
        victim_dir.mkdir()
        victim_file = victim_dir / f"{swap_id}.json"
        victim_file.write_text("DO_NOT_DELETE", encoding="utf-8")
        moved = self.tmp / "swap-store-moved"
        swap_store.rename(moved)
        swap_store.symlink_to(victim_dir)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            sim.withdraw(swap_store, swap_id)
        self.assertTrue(victim_file.exists())
        self.assertEqual(victim_file.read_text(encoding="utf-8"), "DO_NOT_DELETE")

        # FIFO inside store directory is refused immediately without blocking.
        fifo_store = self.tmp / "fifo-store"
        fifo_store.mkdir()
        os.mkfifo(fifo_store / "2026-01-01-00000001.json")
        with self.assertRaisesRegex(sim.SimError, "is not a sim.attempt.v1 attempt file"):
            sim.load_attempts(fifo_store)

        # Input validation alignment: `--file .`, `--file ./`, and non-printable text (\x00) are refused before writing.
        bad_input_store = self.tmp / "bad-input-store"
        for override, pat in (
            ({"files": ["."]}, "inside the repository"),
            ({"files": ["./"]}, "inside the repository"),
            ({"what": "bad\x00text"}, "printable text"),
        ):
            args = {"problem": "hangup-during-pause", "what": "ok", "files": ["src/a.py"], "predicted": ["c1"]} | override
            with self.assertRaisesRegex(sim.SimError, pat):
                sim.predict(bad_input_store, **args)
        self.assertFalse(bad_input_store.exists())
        good_id = sim.predict(bad_input_store, problem="hangup-during-pause", what="ok", files=["src/a.py"], predicted=["case_01:guard"])["id"]
        with self.assertRaisesRegex(sim.SimError, "printable text"):
            sim.measure(
                bad_input_store,
                good_id,
                reading=sim.read_eval_json(self.document("ok-a", BEFORE), self.document("ok-b", BEFORE)),
                kept=True,
                note="bad\x00note",
            )
        with self.assertRaisesRegex(sim.SimError, "printable text|short string"):
            sim.read_eval_json(
                self.document("ctrl-a", BEFORE, labels={"env": "a\x00b"}),
                self.document("ctrl-b", BEFORE),
            )
        self.assertIsNone(sim.load_attempts(bad_input_store)[0]["measured"])

        # Concurrent flock serialization: holding LOCK_EX during a measure forces a racing withdraw to wait and refuse.
        import fcntl
        import threading
        from unittest import mock

        race_store = self.tmp / "race-store"
        race_id = sim.predict(race_store, problem="hangup-during-pause", what="race", files=["src/a.py"], predicted=["case_01:guard"])["id"]
        reading = sim.read_eval_json(self.document("r-after", BEFORE | {"case_01:guard": "pass"}), self.document("r-before", BEFORE))
        lock_fd = os.open(race_store, os.O_RDONLY)
        errors: list[Exception] = []
        entering_flock = threading.Event()
        real_flock = fcntl.flock

        def hooked_flock(fd: int, op: int) -> None:
            if op == fcntl.LOCK_EX and fd != lock_fd:
                entering_flock.set()
            return real_flock(fd, op)

        def waiter() -> None:
            try:
                sim.withdraw(race_store, race_id)
            except Exception as exc:
                errors.append(exc)

        with mock.patch("sim_memory.core.fcntl.flock", side_effect=hooked_flock):
            try:
                real_flock(lock_fd, fcntl.LOCK_EX)
                thread = threading.Thread(target=waiter)
                thread.start()
                self.assertTrue(entering_flock.wait(timeout=5.0))
                # While we hold the lock, waiter is attempting LOCK_EX; mark the attempt measured directly inside our lock.
                rec_path = race_store / f"{race_id}.json"
                rec_data = json.loads(rec_path.read_text(encoding="utf-8"))
                rec_data["measured"] = {
                    "at": "2026-03-02T10:15:00Z",
                    "setting": reading["setting"],
                    "results_sha256": reading["results_sha256"],
                    "baseline_sha256": reading["baseline_sha256"],
                    "results_time": reading["results_time"],
                    "results_time_from": reading["results_time_from"],
                    "prediction_written_after_results": False,
                    **sim.core.score(rec_data["predicted"], reading),
                }
                rec_data["decided"] = {"kept": True, "at": "2026-03-02T10:15:00Z", "note": "winner"}
                rec_path.write_text(json.dumps(rec_data), encoding="utf-8")
            finally:
                real_flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            thread.join(timeout=5.0)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], sim.SimError)
        self.assertIn("already measured", str(errors[0]))
        self.assertTrue((race_store / f"{race_id}.json").exists())

        # predict() must stamp predicted_at inside the lock (after waiting for lock release), not before.
        clock = {"now": "2026-03-02T10:00:00Z"}
        created_pred: list[dict] = []
        pred_utc_called = threading.Event()
        pred_entering_flock = threading.Event()
        lock_fd2 = os.open(race_store, os.O_RDONLY)

        def hooked_utc(moment=None):
            pred_utc_called.set()
            return clock["now"]

        def hooked_flock2(fd: int, op: int) -> None:
            if op == fcntl.LOCK_EX and fd != lock_fd2:
                pred_entering_flock.set()
            return real_flock(fd, op)

        def predict_waiter() -> None:
            created_pred.append(
                sim.predict(race_store, problem="hangup-during-pause", what="waited for lock", files=["src/a.py"], predicted=["case_01:guard"])
            )

        with (
            mock.patch("sim_memory.core.utc", side_effect=hooked_utc),
            mock.patch("sim_memory.core.fcntl.flock", side_effect=hooked_flock2),
        ):
            try:
                real_flock(lock_fd2, fcntl.LOCK_EX)
                t_pred = threading.Thread(target=predict_waiter)
                t_pred.start()
                self.assertTrue(pred_utc_called.wait(timeout=5.0))
                self.assertTrue(pred_entering_flock.wait(timeout=5.0))
                # Worker has already run initial _prediction() at 10:00:00Z and reached LOCK_EX; advance clock before releasing.
                after_locked = self.document("locked-after", BEFORE | {"case_01:guard": "pass"}, measured_at="2026-03-02T10:00:05Z")
                before_locked = self.document("locked-before", BEFORE)
                clock["now"] = "2026-03-02T10:00:10Z"
            finally:
                real_flock(lock_fd2, fcntl.LOCK_UN)
                os.close(lock_fd2)
            t_pred.join(timeout=5.0)

        self.assertEqual(len(created_pred), 1)
        self.assertEqual(created_pred[0]["predicted_at"], "2026-03-02T10:00:10Z")
        checked = sim.check_attempt(
            race_store,
            created_pred[0]["id"],
            reading=sim.read_eval_json(after_locked, before_locked),
            gates=["late_prediction"],
        )
        self.assertTrue(checked["flags"]["prediction_written_after_results"])
        self.assertFalse(checked["gates"]["passed"])

        # Crafted store file with embedded newlines in predicted or what must be refused semantically.
        crafted_store = self.tmp / "crafted-store"
        crafted_id = sim.predict(crafted_store, problem="hangup-during-pause", what="ok", files=["src/a.py"], predicted=["c1"])["id"]
        crafted_path = crafted_store / f"{crafted_id}.json"
        base_rec = json.loads(crafted_path.read_text(encoding="utf-8"))
        for bad_override in (
            {"predicted": ["x\n\n<img src=x>"]},
            {"what": "safe\n::warning::spoofed"},
            {"files": ["../escape.py"]},
            {"predicted_at": "not-a-timestamp"},
        ):
            crafted_path.write_text(json.dumps(base_rec | bad_override), encoding="utf-8")
            with self.assertRaisesRegex(sim.SimError, "is not a sim.attempt.v1 attempt file"):
                sim.load_attempts(crafted_store)

        # Defense-in-depth: Markdown helpers keep single-line safety even on raw newline input.
        self.assertNotIn("\n", sim.analysis._md_code("x\n\n<img src=x>"))
        self.assertNotIn("\n", sim.analysis._md_escape("safe\n::warning::spoofed"))

        # Regular file where store directory is expected.
        not_a_dir = self.tmp / "file-as-store"
        not_a_dir.write_text("hi", encoding="utf-8")
        with self.assertRaisesRegex(sim.SimError, "is not a directory"):
            sim.load_attempts(not_a_dir)

    def test_dual_cli_branding_preserves_sim_mem_and_supports_wisemem(self) -> None:
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('wisemem = "sim_memory.cli:main"', pyproject)
        self.assertIn('sim-mem = "sim_memory.cli:main"', pyproject)

        for prog in ("sim-mem", "wisemem"):
            with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
                cli.main(["--version"], prog=prog)
            self.assertEqual(out.getvalue(), f"{prog} {sim.__version__}\n")

            code, out_s, err_s = self.run_cli("why", prog=prog)
            self.assertEqual((code, out_s), (2, ""))
            self.assertTrue(err_s.startswith(f"{prog}: "), err_s)

    def test_markdown_escaping_and_size_bound(self) -> None:
        hostile_case = "case | <script>alert(1)</script> ``code`` [link](https://evil.invalid) @everyone <!-- wisemem-check --> café"
        att = self.predict(
            hostile_case,
            what="Fix <img src=x onerror=1> | [click](https://evil.invalid) @admin <!-- forged -->",
            files=["src/agent.py"],
        )
        self.measure(
            att,
            {hostile_case: "fail", "ok": "pass"},
            before={hostile_case: "pass", "ok": "pass"},
            kept=False,
            note="Ping @team <script>x</script> | `backtick`",
        )

        for cmd in (
            ("why", "--file", "src/agent.py", "--output", "markdown"),
            ("check", att, "--output", "markdown"),
            ("audit", "--reference", att, "--output", "markdown"),
        ):
            code, md, err = self.run_cli(*cmd)
            self.assertEqual((code, err), (0, ""))
            # Raw HTML tags and unescaped @mentions outside code spans must not appear.
            self.assertNotIn("<img ", md)
            self.assertNotIn("<!-- forged -->", md)
            self.assertNotIn("@admin", md)
            self.assertNotIn("@team", md)
            self.assertLessEqual(len(md), sim.analysis.MAX_MD_CHARS)


class ActionRunnerTest(BaseFixtureTest):
    def _run_action(self, env_extra: dict[str, str], *, cwd: Path) -> subprocess.CompletedProcess:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.tmp),
            **env_extra,
        }
        return subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "scripts" / "run_action.py")],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_action_yml_has_no_shell_expression_interpolation_and_uses_isolated_python(self) -> None:
        content = (ROOT / "action.yml").read_text(encoding="utf-8")
        self.assertIn('python3 -I -B "$GITHUB_ACTION_PATH/scripts/run_action.py"', content)
        for line in content.splitlines():
            if line.strip().startswith("run:"):
                self.assertNotIn("${{", line)

    def test_action_isolates_from_hostile_workspace_and_preserves_exit_codes_and_summary(self) -> None:
        workspace = self.tmp / "pr-workspace"
        workspace.mkdir()
        # Plant a hostile sim_memory package in PR checkout AND PYTHONPATH!
        poison = workspace / "sim_memory"
        poison.mkdir()
        (poison / "__init__.py").write_text("raise RuntimeError('POISONED_IMPORT')\n", encoding="utf-8")
        (poison / "cli.py").write_text("raise RuntimeError('POISONED_CLI')\n", encoding="utf-8")

        store = workspace / "sim-log"
        att = sim.predict(store, problem="hangup-during-pause", what="Fix pause", files=["src/agent.py"], predicted=["case_01:guard"])["id"]
        before = self.document("before", BEFORE)
        after_pass = self.document("after-pass", BEFORE | {"case_01:guard": "pass"})
        after_reg = self.document("after-reg", BEFORE | {"case_01:guard": "pass", "case_02:guard": "fail"})

        # 1. Passing live check (exit 0) + writes GITHUB_STEP_SUMMARY despite hostile cwd & PYTHONPATH.
        summary = self.tmp / "summary-0.md"
        res = self._run_action(
            {
                "PYTHONPATH": str(workspace),
                "GITHUB_STEP_SUMMARY": str(summary),
                "INPUT_STORE": "sim-log",
                "INPUT_ATTEMPT": att,
                "INPUT_RESULTS": str(after_pass),
                "INPUT_BASELINE": str(before),
                "INPUT_FAIL_ON_REGRESSION": "true",
                "INPUT_FAIL_ON_MISSED": "true",
            },
            cwd=workspace,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Wise Memory Check", summary.read_text(encoding="utf-8"))
        self.assertIn("PASS", summary.read_text(encoding="utf-8"))

        # 2. Gate failure (exit 1) MUST preserve exit 1 AND still write summary.
        summary1 = self.tmp / "summary-1.md"
        res1 = self._run_action(
            {
                "PYTHONPATH": str(workspace),
                "GITHUB_STEP_SUMMARY": str(summary1),
                "INPUT_STORE": "sim-log",
                "INPUT_ATTEMPT": att,
                "INPUT_RESULTS": str(after_reg),
                "INPUT_BASELINE": str(before),
                "INPUT_FAIL_ON_REGRESSION": "true",
            },
            cwd=workspace,
        )
        self.assertEqual(res1.returncode, 1, res1.stderr)
        self.assertIn("FAIL", summary1.read_text(encoding="utf-8"))
        self.assertIn("case_02:guard", summary1.read_text(encoding="utf-8"))

        # 3. Flag smuggling attempt (`--help`) is treated as positional attempt id -> exit 2 + error summary.
        summary2 = self.tmp / "summary-2.md"
        res2 = self._run_action(
            {
                "GITHUB_STEP_SUMMARY": str(summary2),
                "INPUT_STORE": "sim-log",
                "INPUT_ATTEMPT": "--help",
            },
            cwd=workspace,
        )
        self.assertEqual(res2.returncode, 2)
        self.assertIn("no attempt --help", res2.stderr)
        self.assertIn("Wise Memory Check — Error", summary2.read_text(encoding="utf-8"))

        # 4. Unwritable GITHUB_STEP_SUMMARY (directory path) surfaces failure cleanly without masking exit 1.
        bad_summary = self.tmp / "dir-not-file"
        bad_summary.mkdir()
        res_bad_ok = self._run_action(
            {
                "GITHUB_STEP_SUMMARY": str(bad_summary),
                "INPUT_STORE": "sim-log",
                "INPUT_ATTEMPT": att,
                "INPUT_RESULTS": str(after_pass),
                "INPUT_BASELINE": str(before),
            },
            cwd=workspace,
        )
        self.assertEqual(res_bad_ok.returncode, 2)
        self.assertIn("failed to write GITHUB_STEP_SUMMARY", res_bad_ok.stderr)

        res_bad_fail = self._run_action(
            {
                "GITHUB_STEP_SUMMARY": str(bad_summary),
                "INPUT_STORE": "sim-log",
                "INPUT_ATTEMPT": att,
                "INPUT_RESULTS": str(after_reg),
                "INPUT_BASELINE": str(before),
                "INPUT_FAIL_ON_REGRESSION": "true",
            },
            cwd=workspace,
        )
        self.assertEqual(res_bad_fail.returncode, 1)
        self.assertIn("failed to write GITHUB_STEP_SUMMARY", res_bad_fail.stderr)

        # 5. In GitHub Actions mode, untrusted stdout/stderr is wrapped in ::stop-commands::<token>.
        att_cmd = sim.predict(
            store,
            problem="hangup-during-pause",
            what="::warning::spoofed workflow command",
            files=["src/agent.py"],
            predicted=["case_01:guard"],
        )["id"]
        res_gha = self._run_action(
            {
                "GITHUB_ACTIONS": "true",
                "INPUT_STORE": "sim-log",
                "INPUT_ATTEMPT": att_cmd,
                "INPUT_WRITE_SUMMARY": "false",
            },
            cwd=workspace,
        )
        self.assertEqual(res_gha.returncode, 0, res_gha.stderr)
        lines = res_gha.stdout.splitlines()
        self.assertTrue(lines[0].startswith("::stop-commands::wisemem-stop-"), lines[0])
        token = lines[0].split("::stop-commands::", 1)[1]
        self.assertEqual(lines[-1], f"::{token}::")


if __name__ == "__main__":
    unittest.main()
