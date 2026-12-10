"""The experiment log: what it records, what it refuses, and what it never touches.

Every results document here is a fixture with made-up case names.  No evaluator runs.
"""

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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import wisemem as sim  # noqa: E402
from wisemem import cli  # noqa: E402

BEFORE = {"case_01:guard": "fail", "case_01:latency": "pass", "case_02:guard": "pass", "case_02:language": "skip"}
INSTRUMENT = {"manifest_sha256": "a" * 64, "harness_sha256": "b" * 64}


def block(text: str, attempt: str) -> str:
    """One attempt's lines in the view."""
    start = text.index(f"- {attempt}:")
    ends = [position for position in (text.find("\n- ", start), text.find("\n## ", start)) if position != -1]
    return text[start:min(ends)] if ends else text[start:]


class LogTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.store = self.tmp / "store"

    def document(self, name: str, cases: dict, **overrides) -> Path:
        document = {"schema": sim.EVAL_SCHEMA, "evaluator_id": "fixture-eval", "benchmark_id": "fixture-pack",
                    "instrument": INSTRUMENT, "candidate_ref": {"before": "1" * 40, "after": "2" * 40}.get(name, "3" * 40),
                    "cases": cases} | overrides
        path = self.tmp / f"{name}.json"
        path.write_text(json.dumps({key: value for key, value in document.items() if value is not None}), encoding="utf-8")
        return path

    def predict(self, *predicted: str, problem: str = "hangup-during-pause", what: str = "Wait for sustained silence") -> str:
        return sim.predict(self.store, problem=problem, what=what, files=["src/agent.py"], predicted=predicted)["id"]

    def measure(self, attempt: str, after: dict, *, kept: bool, before: dict = BEFORE, note: str = "", **overrides) -> dict:
        reading = sim.read_eval_json(self.document("after", after, **overrides), self.document("before", before))
        return sim.measure(self.store, attempt, reading=reading, kept=kept, note=note)

    def stored(self) -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in self.store.iterdir()}

    # -- measured is computed, decided is stated -----------------------------

    def test_a_change_kept_although_it_fixed_nothing_reads_as_exactly_that(self) -> None:
        attempt = self.predict("case_01:guard")
        record = self.measure(attempt, BEFORE, kept=True)

        self.assertEqual(record["measured"]["fixed"], [])
        self.assertEqual(record["measured"]["missed"], [{"id": "case_01:guard", "was": "fail", "now": "fail"}])
        self.assertEqual(record["decided"]["kept"], True)
        text = sim.view(self.store)
        self.assertIn("measured: 0 of 1 predicted fixed, 1 missed", text)
        self.assertIn("decided: KEPT by the author, although nothing predicted was fixed", text)
        self.assertNotIn("ACCEPTED", text.upper())
        self.assertNotIn("VERIFIED", text.upper())

    def test_fixed_means_it_did_not_pass_in_the_baseline_and_passes_now(self) -> None:
        attempt = self.predict("case_01:guard", "case_01:latency", "case_02:language", "case_09:absent")
        after = {"case_01:guard": "pass", "case_01:latency": "pass", "case_02:guard": "fail", "case_02:language": "pass"}
        measured = self.measure(attempt, after, kept=False)["measured"]

        self.assertEqual([row["id"] for row in measured["fixed"]], ["case_01:guard", "case_02:language"])
        self.assertEqual(measured["already_passing"], ["case_01:latency"])
        self.assertEqual(measured["missed"], [{"id": "case_09:absent", "was": "not asked", "now": "not asked"}])
        self.assertEqual(measured["regressed"], [{"id": "case_02:guard", "was": "pass", "now": "fail"}])
        self.assertEqual(measured["also_improved"], [])
        self.assertEqual(measured["counts"], {"pass": 3, "fail": 1, "skip": 0})
        text = sim.view(self.store)
        self.assertIn("decided: DROPPED by the author", text)
        self.assertIn("regressed: case_02:guard (pass -> fail)", text)
        self.assertIn("compared by sim-default", text)

    def test_the_librarys_own_rule_counts_a_fail_that_became_a_skip_as_regressed(self) -> None:
        before = {"a": "pass", "b": "fail", "c": "skip", "d": "fail", "e": "skip", "f": "pass"}
        after = {"a": "skip", "b": "skip", "c": "fail", "d": "pass", "e": "pass", "f": "pass"}
        measured = self.measure(self.predict("d"), after, before=before, kept=True)["measured"]
        self.assertEqual([row["id"] for row in measured["regressed"]], ["a", "b", "c"])
        self.assertEqual([row["id"] for row in measured["fixed"] + measured["also_improved"]], ["d", "e"])
        self.assertIn("decided: KEPT by the author, although 3 regressed", sim.view(self.store))

    def test_an_evaluators_own_rule_decides_what_regressed_and_nothing_else(self) -> None:
        after = BEFORE | {"case_01:guard": "pass", "case_02:language": "pass"}
        comparison = {"rule": "fixture-rule", "regressed": ["case_02:guard"]}  # a pass that stayed a pass, by its own rule
        record = self.measure(self.predict("case_01:guard", "case_02:language", "case_01:latency"), after, kept=True,
                              comparison=comparison, detail={"case_01:guard": "5/5"})
        measured = record["measured"]

        # Fixed is read from the two status maps whatever the evaluator's rule says: fail to pass, and skip to pass.
        self.assertEqual(measured["fixed"], [{"id": "case_01:guard", "was": "fail", "now": "pass 5/5"},
                                             {"id": "case_02:language", "was": "skip", "now": "pass"}])
        self.assertEqual(measured["already_passing"], ["case_01:latency"])
        self.assertEqual(measured["regressed"], [{"id": "case_02:guard", "was": "pass", "now": "pass"}])
        self.assertEqual(measured["setting"]["comparison_rule"], "fixture-rule")
        self.assertIn("compared by fixture-rule", sim.view(self.store))

        silent = self.predict("t")  # an evaluator whose rule says nothing about a case that turned pass
        measured = self.measure(silent, {"t": "pass", "u": "pass"}, before={"t": "fail", "u": "skip"}, kept=True,
                                comparison={"rule": "custom", "regressed": []})["measured"]
        self.assertEqual(([row["id"] for row in measured["fixed"]], measured["already_passing"]), (["t"], []))
        self.assertEqual([row["id"] for row in measured["also_improved"]], ["u"])
        self.assertIn("decided: KEPT by the author\n", block(sim.view(self.store), silent))
        refused = {
            "does not list": {"rule": "r", "regressed": ["case_77:absent"]},
            "names a case": {"rule": "r", "regressed": [{}]},
            "regressed, but it did not pass in the baseline and passes now": {"rule": "r", "regressed": ["case_01:guard"]},
            "exactly rule and regressed": {"rule": "r", "regressed": [], "improved": []},
            "exactly rule": {"rule": "r"},
            "not a plain identifier": {"rule": "two words", "regressed": []},
        }
        for message, wrong in refused.items():
            with self.subTest(message), self.assertRaisesRegex(sim.SimError, message):
                self.measure(self.predict("case_01:guard"), after, kept=True, comparison=wrong)

    def test_the_decision_is_asked_for_and_never_assumed(self) -> None:
        attempt = self.predict("case_01:guard")
        arguments = ["--store", str(self.store), "measure", attempt, "--results", str(self.document("after", BEFORE)),
                     "--baseline", str(self.document("before", BEFORE))]
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(arguments)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main([*arguments, "--kept", "--dropped"])
        self.assertIsNone(sim.load_attempts(self.store)[0]["measured"])
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(cli.main([*arguments, "--dropped", "--note", "nothing moved"]), 0)
        self.assertIn("DROPPED by the author -- nothing moved", printed.getvalue())

    # -- a run that cannot be compared is refused, not recorded ---------------

    def test_two_runs_that_cannot_be_compared_are_refused_and_nothing_is_recorded(self) -> None:
        refused = {
            "another evaluator": {"evaluator_id": "other-eval"},
            "another benchmark": {"benchmark_id": "other-pack"},
            "another instrument": {"instrument": INSTRUMENT | {"harness_sha256": "f" * 64}},
            "no instrument recorded": {"instrument": None},
            "a case fewer": {"cases": {name: status for name, status in BEFORE.items() if name != "case_02:guard"}},
            "a case more": {"cases": BEFORE | {"case_03:guard": "pass"}},
            "an unknown status": {"cases": BEFORE | {"case_02:guard": "maybe"}},
            "a run that measured nothing": {"cases": dict.fromkeys(BEFORE, "skip")},
        }
        after = self.document("after", BEFORE)
        for name, overrides in refused.items():
            with self.subTest(name):
                attempt = self.predict("case_01:guard")
                baseline = self.document("before", overrides.pop("cases", BEFORE), **overrides)
                with self.assertRaisesRegex(sim.SimError, "not comparable"):
                    sim.measure(self.store, attempt, reading=sim.read_eval_json(after, baseline), kept=True)
                self.assertIsNone(sim.load_attempts(self.store)[-1]["measured"])
        with self.assertRaisesRegex(sim.SimError, "every case in after.json is a skip"):
            sim.read_eval_json(self.document("after", dict.fromkeys(BEFORE, "skip")), self.document("before", BEFORE))
        self.assertEqual(sim.view(self.store).count("NOT MEASURED"), len(refused))
        self.assertNotIn("decided:", sim.view(self.store))

    def test_a_document_that_is_not_the_documented_input_is_refused(self) -> None:
        good = self.document("before", BEFORE)
        refused = {
            "is not a sim.eval_result.v2": {"schema": "sim.eval_result.v1"},
            "unknown \\['manifest_sha256'\\]": {"manifest_sha256": "a" * 64},
            "missing \\['benchmark_id'\\]": {"benchmark_id": None},
            "measured_at must look like": {"measured_at": "yesterday"},
            "source_sha256 must be": {"source_sha256": "abc"},
            "different keys": {"labels": {"harness_sha256": "x"}},
            "stated_by_author may name only": {"stated_by_author": ["cases"]},
        }
        refused = list(refused.items()) + [
            # a case name is one line of printable text, taken exactly as written: nothing is trimmed into another name
            ("' case_03 ' is not a case name", {"cases": BEFORE | {" case_03 ": "pass"}}),
            ("is not a case name", {"cases": BEFORE | {"case_03\n": "pass"}}),
            ("is not a case name", {"cases": BEFORE | {"case\t03": "pass"}}),
            ("is not a case name", {"cases": BEFORE | {"case\u00a003": "pass"}}),  # a no-break space is not printable text
            ("is not a case name", {"cases": BEFORE | {"": "pass"}}),
            ("is not a case name", {"cases": BEFORE | {"c" * 301: "pass"}}),
            # ids and keys stay plain identifiers
            ("not a plain identifier", {"candidate_ref": 7}),
            ("not a plain identifier", {"evaluator_id": " fixture-eval"}),
            ("not a plain identifier", {"labels": {"two words": "x"}}),
            # a detail is a share, so no message text travels in it
            ("detail gives a share", {"detail": {"case_77:absent": "1/1"}}),
            ("detail gives a share", {"detail": {"case_01:guard": "AssertionError: timeout"}}),
            ("detail gives a share", {"detail": {"case_01:guard": "pass 4/5"}}),
            ("detail gives a share", {"detail": {"case_01:guard": 4}}),
            # a value of the wrong type is a refusal, not a traceback and not a silent conversion
            ("stated_by_author may name only", {"stated_by_author": [{}]}),
            ("stated_by_author may name only", {"stated_by_author": "revision"}),
            ("instrument.version must be a short string", {"instrument": {"version": 1}}),
            ("labels.engine must be a short string", {"labels": {"engine": " padded "}}),
            ("measured_at must look like", {"measured_at": 5}),
            ("source_sha256 must be", {"source_sha256": ["c" * 64]}),
        ]
        for message, overrides in refused:
            with self.subTest(message, overrides=sorted(overrides)), self.assertRaisesRegex(sim.SimError, message):
                sim.read_eval_json(self.document("after", overrides.pop("cases", BEFORE), **overrides), good)
        with self.assertRaisesRegex(sim.SimError, "is not a case name"):  # a pair no prediction could have matched
            sim.read_eval_json(self.document("padded-after", {" t ": "pass"}), self.document("padded-before", {" t ": "fail"}))
        with self.assertRaisesRegex(sim.SimError, "a baseline carries no comparison"):
            sim.read_eval_json(good, self.document("other", BEFORE, comparison={"rule": "r", "regressed": []}))
        (self.tmp / "broken.json").write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(sim.SimError, "is not JSON"):
            sim.read_eval_json(self.tmp / "broken.json", good)

    # -- prediction timing is recorded, not enforced --------------------------

    def test_a_prediction_written_after_the_results_says_so(self) -> None:
        after, before = self.document("after", BEFORE), self.document("before", BEFORE)
        old = time.time() - 60 * 86400
        os.utime(after, (old, old))
        late = self.predict("case_01:guard")
        record = sim.measure(self.store, late, reading=sim.read_eval_json(after, before), kept=False)
        self.assertTrue(record["measured"]["prediction_written_after_results"])
        self.assertEqual(record["measured"]["results_time_from"], "file")
        self.assertIn("PREDICTION WRITTEN AFTER THE RESULTS", sim.view(self.store))

        early = self.predict("case_01:guard")
        ahead = time.time() + 3600
        os.utime(after, (ahead, ahead))
        record = sim.measure(self.store, early, reading=sim.read_eval_json(after, before), kept=False)
        self.assertFalse(record["measured"]["prediction_written_after_results"])
        self.assertEqual(sim.view(self.store).count("PREDICTION WRITTEN AFTER THE RESULTS"), 1)
        self.assertIn("(clock times, not proof)", sim.view(self.store))

    def test_the_time_and_hash_a_converted_document_states_win_over_the_converted_file(self) -> None:
        # A converter writes its document now, about a run that finished long ago.
        after = self.document("after", BEFORE, measured_at="2026-01-31T12:00:00Z", source_sha256="c" * 64)
        ahead = time.time() + 3600
        os.utime(after, (ahead, ahead))
        record = sim.measure(self.store, self.predict("case_01:guard"),
                             reading=sim.read_eval_json(after, self.document("before", BEFORE)), kept=False)
        measured = record["measured"]
        self.assertEqual((measured["results_time"], measured["results_time_from"]), ("2026-01-31T12:00:00Z", "document"))
        self.assertEqual(measured["results_sha256"], "c" * 64)
        self.assertTrue(measured["prediction_written_after_results"])
        self.assertIn("results 2026-01-31T12:00:00Z (from the document)", sim.view(self.store))
        loose = sim.read_eval_json(self.document("after", BEFORE, measured_at="2026-1-31T2:00:00Z"), self.document("before", BEFORE))
        self.assertEqual(loose["results_time"], "2026-01-31T02:00:00Z")  # stored as parsed, so times compare as text

    # -- a prediction can be corrected or withdrawn until it is measured ------

    def test_an_unmeasured_prediction_can_be_amended_and_its_time_moves(self) -> None:
        attempt = self.predict("case_01:gaurd")
        path = self.store / f"{attempt}.json"
        record = json.loads(path.read_text(encoding="utf-8")) | {"predicted_at": "2026-01-01T00:00:00Z"}
        path.write_text(json.dumps(record), encoding="utf-8")

        amended = sim.amend(self.store, attempt, predicted=["case_01:guard"])
        self.assertEqual(amended["predicted"], ["case_01:guard"])
        self.assertEqual((amended["what"], amended["files"], amended["id"]), ("Wait for sustained silence", ["src/agent.py"], attempt))
        self.assertGreater(amended["predicted_at"], "2026-01-01T00:00:00Z")  # an amended prediction is a new prediction
        self.assertEqual(list(self.stored()), [f"{attempt}.json"])
        sim.amend(self.store, attempt, problem="other-problem", what="Another change", files=[])
        self.assertIn("## other-problem\n- " + attempt + ": Another change\n    predicted to fix (1): case_01:guard", sim.view(self.store))
        for message, arguments in {"nothing to amend": {}, "at least one": {"predicted": []}}.items():
            with self.subTest(message), self.assertRaisesRegex(sim.SimError, message):
                sim.amend(self.store, attempt, **arguments)
        self.assertEqual(sim.load_attempts(self.store)[0]["what"], "Another change")

    def test_an_unmeasured_prediction_can_be_withdrawn_and_leaves_nothing(self) -> None:
        keep, typo = self.predict("case_01:guard"), self.predict("case_01:gaurd")
        sim.withdraw(self.store, typo)
        self.assertEqual(list(self.stored()), [f"{keep}.json"])
        self.assertIn("1 attempt(s) on 1 problem(s); 0 measured.", sim.view(self.store))
        with self.assertRaisesRegex(sim.SimError, f"no attempt {typo}"):
            sim.withdraw(self.store, typo)

    def test_a_measured_attempt_can_be_neither_measured_again_nor_amended_nor_withdrawn(self) -> None:
        attempt = self.predict("case_01:guard")
        self.measure(attempt, BEFORE, kept=False)
        before = self.stored()
        with self.assertRaisesRegex(sim.SimError, "already measured"):
            self.measure(attempt, BEFORE | {"case_01:guard": "pass"}, kept=True)
        with self.assertRaisesRegex(sim.SimError, "already measured"):
            sim.amend(self.store, attempt, predicted=["case_01:latency"])
        with self.assertRaisesRegex(sim.SimError, "already measured"):
            sim.withdraw(self.store, attempt)
        self.assertEqual(self.stored(), before)

    # -- one file per attempt -------------------------------------------------

    def test_two_attempts_are_two_files_and_neither_write_touches_another_file(self) -> None:
        first = self.predict("case_01:guard")
        before = self.stored()
        second = self.predict("case_02:guard", problem="wrong-opening-language")
        self.measure(second, BEFORE, kept=False)

        self.assertEqual(sorted(self.stored()), sorted([f"{first}.json", f"{second}.json"]))
        self.assertEqual({name: (self.store / name).read_bytes() for name in before}, before)
        self.assertRegex(first, r"^\d{4}-\d{2}-\d{2}-[0-9a-f]{8}$")
        for record in sim.load_attempts(self.store):
            self.assertEqual(set(record), {"schema", "id", "problem", "what", "files", "predicted", "predicted_at", "measured", "decided"})

    def test_two_git_branches_that_each_add_an_attempt_merge_without_a_conflict(self) -> None:
        repo = self.tmp / "repo"
        store = repo / "sim-log"

        def git(*arguments: str) -> str:
            done = subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                   "-c", "commit.gpgsign=false", *arguments], capture_output=True, text=True,
                                  env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
            return done.stdout

        repo.mkdir()
        git("init", "-q", "-b", "main")
        shared = sim.predict(store, problem="hangup-during-pause", what="Shared start", files=[], predicted=["case_01:guard"])["id"]
        git("add", "-A")
        git("commit", "-q", "-m", "start")
        added = {}
        for branch in ("left", "right"):
            git("checkout", "-q", "-b", branch, "main")
            added[branch] = sim.predict(store, problem="hangup-during-pause", what=f"Idea from {branch}", files=[],
                                        predicted=["case_01:guard"])["id"]
            if branch == "left":  # one branch also measures an attempt of its own
                reading = sim.read_eval_json(self.document("after", BEFORE), self.document("before", BEFORE))
                sim.measure(store, added[branch], reading=reading, kept=False)
            git("add", "-A")
            git("commit", "-q", "-m", branch)
        git("checkout", "-q", "main")
        git("merge", "-q", "--no-ff", "-m", "merge left", "left")
        merged = git("merge", "--no-ff", "-m", "merge right", "right")

        self.assertNotIn("CONFLICT", merged)
        self.assertEqual(git("status", "--porcelain"), "")
        self.assertEqual(git("diff", "--name-only", "--diff-filter=U"), "")
        self.assertEqual(sorted(path.stem for path in store.iterdir()), sorted([shared, added["left"], added["right"]]))
        text = sim.view(store)
        self.assertIn("3 attempt(s) on 1 problem(s); 1 measured.", text)
        self.assertIn("Idea from left", text)
        self.assertIn("Idea from right", text)

    def test_a_file_in_the_store_that_is_not_an_attempt_is_an_error(self) -> None:
        attempt = self.predict("case_01:guard")
        good = (self.store / f"{attempt}.json").read_text(encoding="utf-8")
        strays = {
            "notes.md": "remember this",
            ".DS_Store": "",
            "2026-01-01-0000000g.json": good,                                       # not an id
            "2026-01-01-00000000.json": good,                                       # an id, but not this attempt's
            "2026-01-01-00000001.json": json.dumps(json.loads(good) | {"id": "2026-01-01-00000001", "extra": 1}),
            "2026-01-01-00000002.json": "{",
            # the right keys with a value of the wrong type
            "2026-01-01-00000003.json": json.dumps(json.loads(good) | {"id": "2026-01-01-00000003", "predicted": None}),
            "2026-01-01-00000004.json": json.dumps(json.loads(good) | {"id": "2026-01-01-00000004", "files": "src/agent.py"}),
            "2026-01-01-00000007.json": json.dumps(json.loads(good) | {"id": "2026-01-01-00000007", "what": 5}),
            "2026-01-01-00000008.json": json.dumps(json.loads(good) | {"id": "2026-01-01-00000008", "predicted": ["case_01:guard", 2]}),
            "2026-01-01-00000005.json": json.dumps(json.loads(good) | {"id": "2026-01-01-00000005", "measured": {"at": 1}}),
            "2026-01-01-00000006.json": json.dumps(json.loads(good) | {
                "id": "2026-01-01-00000006", "decided": {"kept": True, "at": "2026-01-01T00:00:00Z", "note": ""}}),  # decided, not measured
        }
        for name, content in strays.items():
            with self.subTest(name):
                (self.store / name).write_text(content, encoding="utf-8")
                for call in (lambda: sim.view(self.store), lambda: self.predict("case_02:guard"),
                             lambda: self.measure(attempt, BEFORE, kept=True), lambda: sim.withdraw(self.store, attempt)):
                    with self.assertRaisesRegex(sim.SimError, f"{name} in .* is not a sim.attempt.v1 attempt file"):
                        call()
                (self.store / name).unlink()
        (self.store / "nested").mkdir()
        with self.assertRaisesRegex(sim.SimError, "nested in .* is not"):
            sim.view(self.store)
        (self.store / "nested").rmdir()
        self.assertIn(attempt, sim.view(self.store))
        self.assertIn("(no attempts)", sim.view(self.tmp / "no-such-store"))

    def test_an_attempt_id_that_exists_is_not_overwritten(self) -> None:
        with mock.patch("wisemem.core.uuid.uuid4", return_value=mock.Mock(hex="0" * 32)):
            first = self.predict("case_01:guard")
            before = self.stored()
            with self.assertRaisesRegex(sim.SimError, f"an attempt {first} already exists and is not overwritten"):
                self.predict("case_02:guard", what="Another change")
        self.assertEqual(self.stored(), before)

    def test_the_store_directory_is_created_and_nothing_above_it(self) -> None:
        with self.assertRaisesRegex(sim.SimError, "new-parent is not a directory; the log creates its store directory and nothing above it"):
            sim.predict(self.tmp / "new-parent" / "log", problem="hangup-during-pause", what="x", files=[], predicted=["case_01:guard"])
        self.assertFalse((self.tmp / "new-parent").exists())

    # -- the view --------------------------------------------------------------

    def test_attempts_are_grouped_by_problem_and_an_unmeasured_or_dropped_one_stays_visible(self) -> None:
        self.assertIn("(no attempts)", sim.view(self.store))
        dropped = self.predict("case_01:guard", what="Raise the silence floor")
        self.measure(dropped, BEFORE, kept=False, note="nothing moved")
        waiting = self.predict("case_01:guard", what="Ask the witness first")
        other = self.predict("case_02:language", problem="wrong-opening-language", what="Pin the opening script")

        text = sim.view(self.store)
        hangup, opening = text.index("## hangup-during-pause"), text.index("## wrong-opening-language")
        self.assertTrue(hangup < text.index(dropped) < opening < text.index(other))
        self.assertTrue(hangup < text.index(waiting) < opening)
        self.assertIn("DROPPED by the author -- nothing moved", block(text, dropped))
        self.assertIn("NOT MEASURED", block(text, waiting))
        self.assertIn("3 attempt(s) on 2 problem(s); 1 measured.", text)
        only = sim.view(self.store, problem="wrong-opening-language")
        self.assertIn(other, only)
        self.assertNotIn(dropped, only)

    def test_an_attempt_measured_in_another_setting_is_marked(self) -> None:
        older = self.predict("case_01:guard")
        other = {"instrument": INSTRUMENT | {"manifest_sha256": "e" * 64}}
        reading = sim.read_eval_json(
            self.document("after", BEFORE, labels={"engine": "engine-one"}, uncommitted_edits=True, stated_by_author=["engine"], **other),
            self.document("before", BEFORE, **other))
        sim.measure(self.store, older, reading=reading, kept=True)
        path = self.store / f"{older}.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["measured"]["at"] = "2026-01-01T00:00:00Z"
        path.write_text(json.dumps(record), encoding="utf-8")
        newer = self.predict("case_01:guard")
        self.measure(newer, BEFORE, kept=True)

        text = sim.view(self.store)
        marked = block(text, older)
        self.assertIn("DIFFERENT SETTING from the newest attempt: manifest_sha256 eeeeeeeeeeee (newest aaaaaaaaaaaa); engine engine-one (newest -)", marked)
        self.assertIn("UNCOMMITTED EDITS in the tree behind the results run", marked)
        self.assertIn("engine engine-one (stated), revision 222222222222 against 111111111111", marked)
        self.assertNotIn("DIFFERENT SETTING", block(text, newer))
        self.assertIn("newest fixture-eval setting: benchmark fixture-pack, harness_sha256 bbbbbbbbbbbb, manifest_sha256 aaaaaaaaaaaa", text)

    # -- what reaches the store -------------------------------------------------

    def test_a_malformed_prediction_is_refused_before_anything_is_written(self) -> None:
        refused = [
            ("is not a case name", {"predicted": [" case_01:guard "]}),  # not trimmed into a name that would match
            ("is not a case name", {"predicted": ["case_01:guard\n"]}),
            ("inside the repository", {"files": ["../outside.py"]}),
            ("inside the repository", {"files": ["/Users/someone/project/client.py"]}),
            ("inside the repository", {"files": ["D:/work/project/client.py"]}),
            ("inside the repository", {"files": ["C:client.py"]}),
            ("inside the repository", {"files": ["\\\\server\\share\\client.py"]}),
            ("slug", {"problem": "Not A Slug"}),
            ("slug", {"problem": "hangup-during-pause\n"}),
            ("at least one", {"predicted": []}),
        ]
        for message, override in refused:
            with self.subTest(message, override=override):
                arguments = {"problem": "hangup-during-pause", "what": "Wait for sustained silence",
                             "files": ["src/agent.py"], "predicted": ["case_01:guard"]} | override
                with self.assertRaisesRegex(sim.SimError, message):
                    sim.predict(self.store, **arguments)
        self.assertFalse(self.store.exists())

    def test_text_and_names_are_kept_as_given(self) -> None:
        """No content check: an address, a route or a number in a name or a note is stored as it is."""

        names = {("tests.test_api", "test_get[GET /home/feed]"): "fail",
                 ("tests.test_api", "test_signup[someone@example.com]"): "fail",
                 ("tests.test_api", "test_ok"): "pass"}
        after = {name: "pass" for name in names}
        attempt = sim.predict(self.store, problem="feed-route-404", what="Serve /home/feed again; reported by someone@example.com",
                              files=["src/routes.py"],
                              predicted=["tests.test_api::test_get[GET /home/feed]", "tests.test_api::test_signup[someone@example.com]"])["id"]
        reading = sim.read_junit(self.junit("after", after), self.junit("before", names))
        record = sim.measure(self.store, attempt, reading=reading, kept=True, note="checked with +94770000000")
        self.assertEqual([row["id"] for row in record["measured"]["fixed"]],
                         ["tests.test_api::test_get[GET /home/feed]", "tests.test_api::test_signup[someone@example.com]"])
        self.assertEqual(record["decided"]["note"], "checked with +94770000000")
        self.assertIn("someone@example.com", record["what"])

    # -- JUnit reports ---------------------------------------------------------

    def junit(self, name: str, cases: dict[tuple[str, str], str]) -> Path:
        body = {"pass": "", "fail": "<failure message='boom'>Traceback /Users/someone/project/x.py line 3</failure>",
                "error": "<error message='boom'/>", "skip": "<skipped/>"}
        rows = "".join(f"<testcase classname={json.dumps(classname)} name={json.dumps(test)}>{body[status]}</testcase>"
                       for (classname, test), status in cases.items())
        path = self.tmp / f"{name}.xml"
        path.write_text(f"<testsuites><testsuite name='fixture'>{rows}</testsuite></testsuites>", encoding="utf-8")
        return path

    def test_junit_reports_are_read_as_test_names_and_statuses_only(self) -> None:
        tests = {("tests.test_retry.RetryTest", "test_gives_up"): "fail", ("tests.test_retry.RetryTest", "test_waits"): "pass",
                 ("tests.test_retry", "test_size[two-3]"): "skip", ("", "test_bare"): "error"}
        after = dict(zip(tests, ("pass", "fail", "pass", "error")))
        attempt = self.predict("tests.test_retry.RetryTest::test_gives_up", "tests.test_retry::test_size[two-3]")
        reading = sim.read_junit(self.junit("after", after), self.junit("before", tests), benchmark="unit", revision="abc1234")
        record = sim.measure(self.store, attempt, reading=reading, kept=True)
        measured = record["measured"]

        self.assertEqual([row["id"] for row in measured["fixed"]],
                         ["tests.test_retry.RetryTest::test_gives_up", "tests.test_retry::test_size[two-3]"])
        self.assertEqual(measured["regressed"], [{"id": "tests.test_retry.RetryTest::test_waits", "was": "pass", "now": "fail"}])
        self.assertEqual(measured["counts"], {"pass": 2, "fail": 2, "skip": 0})
        stored = (self.store / f"{attempt}.json").read_text(encoding="utf-8")
        for private in ("Traceback", "/Users/someone", "boom"):
            self.assertNotIn(private, stored)
        self.assertIn("setting: junit, benchmark unit (stated), revision abc1234 (stated); compared by sim-default", sim.view(self.store))
        self.assertIn("decided: KEPT by the author, although 1 regressed", sim.view(self.store))
        both = sim.read_junit(self.junit("after", after), self.junit("before", tests), revision="abc1234", baseline_revision="abc0000")
        sim.measure(self.store, self.predict("test_bare"), reading=both, kept=False)
        self.assertIn("setting: junit, benchmark -, revision abc1234 (stated) against abc0000 (stated); compared by", sim.view(self.store))

    def test_junit_reports_that_cannot_be_compared_are_refused(self) -> None:
        one, two = ("tests.test_retry", "test_one"), ("tests.test_retry", "test_two")
        good = self.junit("good", {one: "pass", two: "fail"})
        refused = {
            "must ask the same cases": self.junit("b1", {one: "pass"}),
            "measured nothing": self.junit("b2", {one: "skip", two: "skip"}),
            "has no cases": self.junit("b3", {}),
            "test_one ' is not a case name": self.junit("b7", {("tests.test_retry", "test_one "): "pass", two: "fail"}),  # padded
        }
        (self.tmp / "b4.xml").write_text("<testsuite><testcase classname='tests.test_retry' name='test_one'/>"
                                         "<testcase classname='tests.test_retry' name='test_one'/></testsuite>", encoding="utf-8")
        (self.tmp / "b5.xml").write_text("<testsuite>", encoding="utf-8")
        for message, baseline in (refused | {"twice": self.tmp / "b4.xml", "is not a JUnit XML report": self.tmp / "b5.xml"}).items():
            with self.subTest(message), self.assertRaisesRegex(sim.SimError, message):
                sim.read_junit(good, baseline)
        with self.assertRaisesRegex(sim.SimError, "every case in b2.xml is a skip"):  # the run with the change measured nothing
            sim.read_junit(refused["measured nothing"], good)
        # A parametrised test that changed between the runs: "test[x y]" before, "test[x_y]" now.  Two names, two cases.
        renamed = self.junit("b10", {("tests", "test[x_y]"): "pass"})
        with self.assertRaisesRegex(sim.SimError, "must ask the same cases \\(differs: tests::test\\[x y\\], tests::test\\[x_y\\]\\)"):
            sim.read_junit(renamed, self.junit("b11", {("tests", "test[x y]"): "fail"}))

    def test_a_runners_own_test_names_are_cases_exactly_as_the_report_writes_them(self) -> None:
        # A Jest-style report (sentences for names), a pytest id with a space and a comma, and a name holding "::".
        logo, users, vector = ("Header renders", "should show the logo"), ("tests.test_api", "test_get[GET /users, 200]"), \
            ("tests.test_cpp", "test_symbol[std::vector]")
        before = self.junit("before", {logo: "fail", users: "fail", vector: "pass", ("Header renders", "should show the menu"): "pass"})
        after = self.junit("after", {logo: "pass", users: "pass", vector: "fail", ("Header renders", "should show the menu"): "pass"})
        attempt = self.predict("Header renders::should show the logo", "tests.test_api::test_get[GET /users, 200]",
                               "Header renders::should show the menu")
        measured = sim.measure(self.store, attempt, reading=sim.read_junit(after, before), kept=True)["measured"]

        self.assertEqual([row["id"] for row in measured["fixed"]],
                         ["Header renders::should show the logo", "tests.test_api::test_get[GET /users, 200]"])
        self.assertEqual(measured["already_passing"], ["Header renders::should show the menu"])
        self.assertEqual(measured["regressed"], [{"id": "tests.test_cpp::test_symbol[std::vector]", "was": "pass", "now": "fail"}])
        # In the view a name with a space is in quotes, so a list of names reads one way only.
        text = sim.view(self.store)
        self.assertIn('    predicted to fix (3): "Header renders::should show the logo", "Header renders::should show the menu", '
                      '"tests.test_api::test_get[GET /users, 200]"\n', text)
        self.assertIn('      fixed: "Header renders::should show the logo" (fail -> pass), '
                      '"tests.test_api::test_get[GET /users, 200]" (fail -> pass)\n', text)
        self.assertIn('      already passing: "Header renders::should show the menu"\n', text)
        self.assertIn("      regressed: tests.test_cpp::test_symbol[std::vector] (pass -> fail)\n", text)

        # The same names in an evaluation document and on the command line.
        spaced = self.predict("test_get[GET /users]", 'says "hello, world"')
        record = self.measure(spaced, {"test_get[GET /users]": "pass", 'says "hello, world"': "fail"},
                              before={"test_get[GET /users]": "fail", 'says "hello, world"': "fail"}, kept=False)
        self.assertEqual([row["id"] for row in record["measured"]["fixed"]], ["test_get[GET /users]"])
        self.assertIn('      missed: "says \\"hello, world\\"" (fail -> fail)\n', sim.view(self.store))
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(cli.main(["--store", str(self.store), "predict", "--problem", "header-logo", "--what", "Show the logo",
                                       "--predict", "Header renders::should show the logo"]), 0)
        self.assertEqual([attempt["predicted"] for attempt in sim.load_attempts(self.store) if attempt["problem"] == "header-logo"],
                         [["Header renders::should show the logo"]])
        self.assertRegex(printed.getvalue(), r"^\d{4}-\d{2}-\d{2}-[0-9a-f]{8}\n$")

    # -- the command line ------------------------------------------------------

    def test_command_line_round_trip(self) -> None:
        def run(*arguments: str) -> tuple[int, str, str]:
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                code = cli.main(["--store", str(self.store), *arguments])
            return code, out.getvalue(), err.getvalue()

        code, attempt, _ = run("predict", "--problem", "hangup-during-pause", "--what", "Wait for sustained silence",
                               "--file", "src/agent.py", "--predict", "case_01:gaurd")
        attempt = attempt.strip()
        self.assertEqual(code, 0)
        self.assertTrue((self.store / f"{attempt}.json").is_file())
        self.assertIn("predicted to fix (1): case_01:guard", run("amend", attempt, "--predict", "case_01:guard")[1])
        self.assertIn(f"- {attempt}: Wait for sustained silence", run("view")[1])
        code, _, errors = run("measure", "2026-01-01-00000000", "--results", "missing.json", "--baseline", "missing.json", "--kept")
        self.assertEqual((code, errors), (2, f"wisemem: no attempt 2026-01-01-00000000 in {self.store}\n"))
        after, before = self.document("after", BEFORE | {"case_01:guard": "pass"}), self.document("before", BEFORE)
        code, _, errors = run("measure", attempt, "--results", str(after), "--baseline", str(before), "--kept", "--revision", "abc")
        self.assertEqual(code, 2)
        self.assertIn("are for --format junit", errors)
        code, text, _ = run("measure", attempt, "--results", str(after), "--baseline", str(before), "--kept")
        self.assertEqual(code, 0)
        self.assertIn("measured: 1 of 1 predicted fixed", text)
        self.assertIn("decided: KEPT by the author\n", text)
        self.assertEqual(run("withdraw", attempt)[0], 2)
        typo = run("predict", "--problem", "hangup-during-pause", "--what", "Typo", "--predict", "x")[1].strip()
        self.assertEqual(run("withdraw", typo), (0, "", ""))
        self.assertNotIn(typo, run("view")[1])
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            cli.main(["--version"])
        self.assertEqual(out.getvalue(), f"wisemem {sim.__version__}\n")


class NothingOutsideTheStoreTest(unittest.TestCase):
    """The log sits beside whatever memory and settings a machine has, and leaves every byte of them alone.

    What this detects: a command that changes, adds or removes any file or
    directory under the fixture home, other than inside the store.  The home,
    the working directory, the XDG directories and the temp directory of each
    command are all under that home.

    What it does not detect: a write to an absolute path outside the fixture
    home, and any read.  Byte equality cannot show that a file was not opened.
    Bytecode caching is switched off for the run, so this says nothing about
    what Python itself writes beside an installed package.
    """

    MEMORY = {
        ".claude/projects/-home-project/memory/MEMORY.md": "- [A rule](a-rule.md) - keep me\n",
        ".claude/projects/-home-project/memory/a-rule.md": "---\nname: a-rule\n---\nkeep me\n",
        ".claude/settings.json": '{"hooks": {}, "permissions": {"allow": []}}\n',
        ".claude.json": '{"mcpServers": {}}\n',
        "AGENTS.md": "# Agents\nUse the project memory.\n",
        ".codex/config.toml": 'model = "fixture"\n',
        "project/AGENTS.md": "# Project agents\n",
        "project/CLAUDE.md": "@AGENTS.md\n",
        "project/.claude/settings.local.json": "{}\n",
        "project/MEMORY.md": "- project memory\n",
    }

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "home"
        for name, content in self.MEMORY.items():
            (self.home / name).parent.mkdir(parents=True, exist_ok=True)
            (self.home / name).write_text(content, encoding="utf-8")
        self.project = self.home / "project"
        self.inputs = self.home / "inputs"
        self.inputs.mkdir()
        (self.home / "tmp").mkdir()
        self.git_repo = self.home / "scan-repo"
        self.git_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.git_repo, check=True)
        (self.git_repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=self.git_repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@e", "-c", "user.name=T", "commit", "-q", "-m", "init"], cwd=self.git_repo, check=True)
        for name, cases in {"before": BEFORE, "after": BEFORE | {"case_01:guard": "pass"}}.items():
            (self.inputs / f"{name}.json").write_text(json.dumps(
                {"schema": sim.EVAL_SCHEMA, "evaluator_id": "fixture-eval", "benchmark_id": "fixture-pack", "cases": cases}), encoding="utf-8")
            status = {"before": "<failure/>", "after": ""}[name]
            (self.inputs / f"{name}.xml").write_text(
                f"<testsuite><testcase classname='tests.t' name='test_a'>{status}</testcase></testsuite>", encoding="utf-8")

    def tree(self, *, without: Path | None = None) -> dict[str, bytes | None]:
        return {str(path.relative_to(self.home)): path.read_bytes() if path.is_file() else None
                for path in sorted(self.home.rglob("*")) if without is None or (path != without and without not in path.parents)}

    def run_cli(self, *arguments: str, store: Path | None) -> subprocess.CompletedProcess:
        environment = {"HOME": str(self.home), "USERPROFILE": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
                       "XDG_DATA_HOME": str(self.home / ".local/share"), "PYTHONPATH": str(ROOT / "src"),
                       "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(self.home / "tmp"), "PATH": os.environ.get("PATH", "")}
        prefix = ["--store", str(store)] if store is not None else []
        return subprocess.run([sys.executable, "-m", "wisemem.cli", *prefix, *arguments], cwd=self.project,
                              env=environment, capture_output=True, text=True)

    def every_command(self, store: Path | None) -> list[str]:
        """Each command once where it succeeds and once where it is refused; the names of the commands that ran."""

        ran = []

        def run(expected: int, *arguments: str) -> str:
            done = self.run_cli(*arguments, store=store)
            self.assertEqual(done.returncode, expected, (arguments, done.stdout, done.stderr))
            ran.append(arguments[0])
            return done.stdout.strip()

        predict = ("predict", "--problem", "hangup-during-pause", "--what", "Wait for sustained silence", "--file", "src/agent.py")
        first = run(0, *predict, "--predict", "case_01:gaurd")
        run(0, "amend", first, "--predict", "case_01:guard")
        run(0, "measure", first, "--results", str(self.inputs / "after.json"), "--baseline", str(self.inputs / "before.json"), "--kept")
        second = run(0, *predict, "--predict", "tests.t::test_a")
        run(0, "measure", second, "--format", "junit", "--results", str(self.inputs / "after.xml"),
            "--baseline", str(self.inputs / "before.xml"), "--dropped", "--note", "not worth it")
        third = run(0, *predict, "--predict", "case_02:guard")
        run(0, "withdraw", third)
        run(0, "view")
        run(0, "view", "--problem", "hangup-during-pause")
        run(0, "why", "--file", "src/agent.py", "--case", "case_01:guard")
        run(0, "why", "--problem", "hangup-during-pause", "--output", "json")
        run(0, "check", first, "--fail-on-regression", "--output", "markdown")
        run(0, "audit", "--reference", first, "--output", "json")
        run(0, "tldr", "--output", "text")
        run(0, "tldr", "--problem", "hangup-during-pause", "--output", "markdown")
        run(0, "tldr", "--output", "json")
        run(0, "scan", "--repo", str(self.git_repo), "--output", "json")
        # ... and the refusals
        run(2, "predict", "--problem", "Not A Slug", "--what", "see ~/.claude/settings.json", "--predict", "case_01:guard")
        run(0, "predict", "--problem", "hangup-during-pause", "--what", "see ~/.claude/settings.json", "--predict", "case_01:guard")
        run(2, "amend", first, "--what", "too late")
        run(2, "withdraw", first)
        run(2, "measure", first, "--results", str(self.inputs / "after.json"), "--baseline", str(self.inputs / "before.json"), "--kept")
        fourth = run(0, *predict, "--predict", "case_01:guard")
        run(2, "measure", fourth, "--results", str(self.home / ".claude.json"), "--baseline", str(self.inputs / "before.json"), "--kept")
        run(2, "measure", fourth, "--format", "junit", "--results", str(self.home / "AGENTS.md"),
            "--baseline", str(self.inputs / "before.xml"), "--kept")
        run(0, "check", fourth, "--results", str(self.inputs / "after.json"), "--baseline", str(self.inputs / "before.json"),
            "--fail-on-regression", "--fail-on-missed")
        run(1, "check", fourth, "--fail-on-unmeasured")
        run(2, "check", fourth, "--fail-on-regression")
        run(2, "why")
        run(2, "audit", "--reference", fourth)
        run(2, "tldr", "--problem", "Not A Slug")
        run(2, "scan", "--repo", str(self.project))
        return ran

    def test_every_command_leaves_memory_and_settings_byte_identical_and_writes_only_in_the_store(self) -> None:
        commands = {action.dest: sorted(action.choices) for action in cli.parser()._actions if action.dest == "command"}["command"]
        for name, store in {"the default store": None, "a named store": self.home / "named-log"}.items():
            with self.subTest(name):
                where = self.project / "sim-log" if store is None else store
                before = self.tree(without=where)
                self.assertEqual(sorted(set(self.every_command(store))), commands)  # no command was left out
                self.assertEqual(self.tree(without=where), before)
                for memory, content in self.MEMORY.items():
                    self.assertEqual((self.home / memory).read_text(encoding="utf-8"), content)
                self.assertEqual(sorted(path.suffix for path in where.iterdir()), [".json"] * 4)
        self.assertFalse((self.home / ".sim").exists())

    def test_a_store_whose_parent_is_missing_is_refused_and_the_parent_is_not_created(self) -> None:
        before = self.tree()
        done = self.run_cli("predict", "--problem", "hangup-during-pause", "--what", "Wait for sustained silence",
                            "--predict", "case_01:guard", store=self.home / "new-parent" / "log")
        self.assertEqual((done.returncode, done.stdout), (2, ""))
        self.assertIn("new-parent is not a directory; the log creates its store directory and nothing above it", done.stderr)
        self.assertEqual(self.tree(), before)


if __name__ == "__main__":
    unittest.main()
