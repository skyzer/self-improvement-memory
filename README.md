# Self-Improvement Memory (SIM)

**An experiment log for changes that are measured by a test.** Before you run the test, you write down which cases your change should fix. After the run, the log computes what was fixed, missed and regressed against a baseline run, and records whether you kept the change. A dropped attempt stays in the log, so the next person (or agent) sees what was already tried on the same problem.

The shape follows the memory of attempted edits in [arXiv:2611.18856](https://arxiv.org/abs/2611.18856). It is one small Python package with no dependencies and one command, `sim-mem`.

## It sits beside your memory and replaces none of it

This is a log of experiments. It is **not** an agent memory and it does not stand in for one.

- It writes inside its store directory and nowhere else.
- It never reads or writes `MEMORY.md`, `CLAUDE.md`, `AGENTS.md`, agent settings, hooks, MCP configuration or anything in your home directory.
- It installs no hook, registers no server and migrates nothing.

A test in this repository runs every command with a home directory full of memory and settings files and checks that each of them is byte-identical afterwards and that nothing was created outside the store.

Keep using whatever memory your project already has. Use this when a change is judged by a test and the outcome is worth leaving for whoever meets the same problem next.

## Quickstart

Requires Python 3.11 or newer.

```bash
pip install -e .
```

**1. Before you run the test, write down what the change should fix.**

```bash
sim-mem predict --problem retry-gives-up-early \
  --what "Retry on a timeout as well as on a 503" \
  --file src/client/retry.py \
  --predict tests.test_retry.RetryTest::test_timeout_is_retried
```

It prints the attempt's id. `--problem` is a slug shared by every attempt at the same problem.

**2. Run your test twice: without the change (the baseline) and with it.**

**3. Record what was measured and what you decided.** One of `--kept` and `--dropped` is required.

```bash
sim-mem measure <attempt> --format junit \
  --results with-the-change.xml --baseline without-it.xml \
  --dropped --note "fixed the timeout case but broke the 503 case"
```

**4. Read the log.**

```bash
sim-mem view
```

```text
## retry-gives-up-early
- 2026-03-02-1f0c9a3e: Retry on a timeout as well as on a 503
    files: src/client/retry.py
    predicted to fix (1): tests.test_retry.RetryTest::test_timeout_is_retried
    measured: 1 of 1 predicted fixed, 0 missed, 0 already passing, 1 regressed, 0 improved without being predicted
      fixed: tests.test_retry.RetryTest::test_timeout_is_retried (fail -> pass)
      regressed: tests.test_retry.RetryTest::test_503_is_retried (pass -> fail)
    decided: DROPPED by the author -- fixed the timeout case but broke the 503 case
    setting: junit, benchmark -, revision -; compared by sim-default; now 41 pass, 1 fail, 0 skip
    results 2026-03-02T10:14:09Z (from the file), prediction 2026-03-02T10:02:51Z (clock times, not proof)
```

A typo in a prediction is corrected with `sim-mem amend <attempt> --predict <case>` or removed with `sim-mem withdraw <attempt>`, as long as the attempt is not measured.

The store is `./sim-log` unless you pass `--store <directory>`. Commit it with your code.

## What you can rely on

- **Measured and decided are separate.** `measured` is computed from the two results files. `decided` is what the author said they did. The view says so when a change was kept although nothing predicted was fixed, or although something regressed.
- **A run that cannot be compared is refused, not recorded.** The two runs must ask the same cases with the same evaluator, benchmark and instrument, and each must have measured something. A refused measurement leaves the attempt unmeasured.
- **An attempt is measured once.** A second run of the same change is a new attempt. A measured attempt cannot be amended or withdrawn.
- **The order of prediction and measurement is recorded, not enforced.** Both are clock times. When the results are older than the prediction, the view says `PREDICTION WRITTEN AFTER THE RESULTS`. Amending a prediction resets its time. Nothing stops anyone from editing a file or its time, so read the timing as evidence.
- **Private-looking text is refused.** The store holds case names, statuses, hashes and the author's short text. Text that looks like a path on someone's machine, an email address, a phone number, a call id or a key is refused before anything is written. Failure messages and tracebacks in a results file are never copied.
- **One file per attempt.** Files are named by date and a random id, and there is no counter or index. Two git branches that each add an attempt add two files and merge without a conflict.
- **Every file in the store is an attempt.** Any other file there is an error that names the file, because a file the view skipped would be an attempt nobody can see.

What counts as fixed: a predicted case is `fixed` when it did not pass in the baseline and passes with the change. One that passed in both runs is `already passing`. One that does not pass with the change is `missed`.

## Attaching it to a test

The log reads two formats. Any test that can write one of them per run can be logged.

### JUnit XML

`--format junit` reads the `testcase` elements of a JUnit report, as `pytest --junitxml`, Gradle, Maven, Jest and most runners write it. A case is `classname::name`. Characters outside `A-Z a-z 0-9 _ . : / @ # [ ] ( ) = , + -` become `_`. A report does not say what it measured, so `--benchmark`, `--revision` and `--baseline-revision` are your statement and the view marks them `(stated)`.

### Evaluation JSON (`sim.eval_result.v2`)

For any other evaluator, write one document per run. A project with its own results format converts it to this.

```json
{
  "schema": "sim.eval_result.v2",
  "evaluator_id": "replay",
  "benchmark_id": "failed-requests-2026-02",
  "instrument": {"manifest_sha256": "…", "judge_sha256": "…"},
  "labels": {"model": "model-a"},
  "candidate_ref": "3f2a9c1",
  "cases": {"case_01:answers_in_time": "pass", "case_02:answers_in_time": "fail"}
}
```

| Key | Meaning |
| --- | --- |
| `evaluator_id`, `benchmark_id` | Required. Which evaluator ran, over which set of cases. Both must be equal in the two runs. |
| `cases` | Required. Case name to `pass`, `fail` or `skip`. Both runs must list the same names. |
| `instrument` | Optional. Short strings (usually hashes) naming what did the measuring. Every entry must be equal in the two runs, or the pair is refused. |
| `labels` | Optional. Short strings shown in the view, such as a model name. They may differ between the two runs. The view marks an attempt whose benchmark, instrument or labels differ from the newest attempt's as `DIFFERENT SETTING`. |
| `candidate_ref` | Optional. The revision that was measured. |
| `uncommitted_edits` | Optional. `true` when the measured tree had edits its revision does not name. |
| `measured_at` | Optional. When the run finished, as `2026-01-31T12:00:00Z`. Without it the file's modification time is used. |
| `source_sha256` | Optional. For a converted document: the hash of the evaluator's own results file. Without it the document itself is hashed. |
| `detail` | Optional. Case name to a short text shown in place of the bare status, such as `pass 4/5`. |
| `comparison` | Optional, in the run with the change only: `{"rule": "<name>", "regressed": [...], "improved": [...]}` when the evaluator has its own rule for what regressed. The view names the rule. An `improved` case must still not pass in the baseline and pass now. |
| `stated_by_author` | Optional. Names of `revision`, `benchmark`, instrument or label entries that a person supplied and the evaluator did not record. |

Unknown keys are refused. Without `comparison`, the log's own rule applies (`sim-default`): regressed is a pass that no longer passes, a fail that became a skip, or a skip that became a fail; improved is anything that did not pass and now passes.

### For agents

[`adapters/skill/SKILL.md`](adapters/skill/SKILL.md) is an optional skill that gives an agent the commands above. It does not change how the agent uses its memory.

## About the earlier version and its benchmark

Version 0.1.0 of this package was a broader memory system with directives, a migration from other memory formats, session hooks, an MCP server and a carry between models. Version 0.2.0 removes all of that; see [CHANGELOG.md](CHANGELOG.md).

The 0.1.0 README carried a benchmark table comparing memory arms rendered into a model's prompt. That benchmark measured the removed parts (the `full`, `paper` and problem-only renders, the carry and the quarantine). It says nothing about this version, so the numbers are no longer in this README. The evaluation report and the benchmark scripts (`docs/EVALUATION.md`, `evals/`) are still in the tree as a record of 0.1.0; they do not run against this version. This version has no benchmark of its own. The 0.1.0 README also claimed that the tool had replaced a multi-gigabyte memory database and several hundred memory files on a workstation; that replacement was undone and the claim is withdrawn.

## Development

```bash
python3 -m unittest discover -s tests -v
```

MIT licence.
