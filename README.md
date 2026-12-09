# Self-Improvement Memory (SIM)

**An experiment log for changes that are measured by a test.** Before you run the test, you write down which cases your change should fix. After the run, the log computes what was fixed, missed and regressed against a baseline run, and records whether you kept the change. A dropped attempt stays in the log, so the next person (or agent) sees what was already tried on the same problem.

The shape follows the memory of attempted edits in [arXiv:2611.18856](https://arxiv.org/abs/2611.18856). It is one small Python package with no dependencies and one command, `sim-mem`.

## What it changes

An example. A voice agent hangs up while the caller is still looking for their account number:

> **Agent:** Can you give me your account number?
> **Caller:** One second, let me find it…
> *(four seconds of silence)*
> **Agent:** Thank you for calling, goodbye.

Someone edits the prompt to fix it and re-runs the recorded test calls.

| Situation | Without the log | With the log |
| --- | --- | --- |
| The fix is claimed | "Fixed the hang-up" in a pull request. Nobody checks it against the case. | `1 of 1 predicted fixed`, or `0 of 1 predicted fixed`. |
| The fix breaks another case | The pass count is unchanged, so it looks harmless. | One case `fixed`, one `regressed`, both named. |
| The change fixed nothing and was kept | Reads as a success. | `KEPT by the author, although nothing predicted was fixed`. |
| The claim was written after seeing the results | Looks like a prediction. | `PREDICTION WRITTEN AFTER THE RESULTS`. |
| Someone meets the same problem a month later | Starts from zero and may retry what already failed. | Reads what was tried, what it did and why it was dropped. |

## Where it can be used

Anywhere a change is judged by named cases that pass or fail and can be run again:

- **Agent prompts and skills**, judged by replayed conversations or an eval set.
- **A model upgrade**, judged by the same eval set before and after.
- **Flaky or failing tests**, judged by the unit-test report.
- **Bug fixes with a regression suite**, in any language whose runner writes JUnit XML.
- **Anything else** that can write a list of case names with pass, fail or skip.

It does not fit a change with no repeatable test, or a single number such as latency with no cases behind it.

## It sits beside your memory and replaces none of it

This is a log of experiments. It is **not** an agent memory and it does not stand in for one.

- Its code writes only inside the store directory. It creates that one directory and nothing above it.
- It reads only the store and the two results files you name in `measure`.
- It installs no hook, registers no server and migrates nothing.

A test in this repository runs every command with a fixture home directory full of memory and settings files (`MEMORY.md`, `CLAUDE.md`, `AGENTS.md`, agent settings, MCP configuration) and checks that every file under that home is byte-identical afterwards and that nothing was added outside the store. [Known limits](#known-limits) says what that test cannot show.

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
- **The store keeps what it is given.** Case names, statuses, hashes, short labels and your own text (`--problem`, `--what`, `--file`, `--note`) are written with no check of their content (free text has its white space collapsed, and `--file` its slashes made forward). Put no secret in them, and read an attempt file before you publish it.
- **No message text is copied from a results file.** From a JUnit report only test names and statuses are read. From an evaluation document only the keys in the table below are read: per case that is a status and an optional share such as `4/5`. `instrument` and `labels` are short strings the evaluator chooses.
- **A name is taken exactly as written, or refused.** A case name is any one line of printable text, 1 to 300 characters, with no white space at either end: `tests.test_retry::test_waits`, `Header renders::should show the logo`, `test_get[GET /users]`. It is never trimmed or rewritten, in a report, in an evaluation document or in `--predict`, so two different names are always two different cases and a prediction matches character by character. Ids and keys (the evaluator, the benchmark, a revision, a rule name, instrument and label keys) are plain identifiers: letters, digits and `_ . : / @ # [ ] ( ) = , + -`, with no spaces.
- **One file per attempt.** Files are named by date and a random id, and there is no counter or index. Two git branches that each add an attempt add two files and merge without a conflict.
- **Every file in the store is an attempt.** Any other file there is an error that names the file, because a file the view skipped would be an attempt nobody can see.

What counts as fixed: a predicted case is `fixed` when it did not pass in the baseline and passes with the change. One that passed in both runs is `already passing`. One that does not pass with the change is `missed`. These are read from the statuses of the two runs and from nothing else. An evaluator's own rule can decide only what `regressed`.

### Known limits

- **Two commands at the same moment.** There is no lock. Two processes that measure or amend the same attempt at once can both pass the "not measured yet" check, and the later write wins.
- **Times have one-second resolution.** A prediction written in the same second as the results is not flagged as written after them.
- **A JUnit id does not record where the classname ends.** `classname::name` is joined as written. A report that lists the same id twice is refused; two reports in which a test moved between class and name around a `::` are not told apart.
- **A label or instrument key named `baseline_revision`.** When a results document has such a key and lists it in `stated_by_author`, the view also marks the baseline revision `(stated)`.
- **The untouched-home test compares files.** It detects a change to any file under its fixture home. It cannot detect a read, or a write to an absolute path outside that home. Python may also cache bytecode beside the installed package, as it does for any package.

## Attaching it to a test

The log reads two formats. Any test that can write one of them per run can be logged.

### JUnit XML

`--format junit` reads the `testcase` elements of a JUnit report, as `pytest --junitxml`, Gradle, Maven, Jest and most runners write it. A case is `classname::name`, exactly as the report writes them, spaces and punctuation included; with no classname it is the name alone. No character of a name is replaced, so a test that was renamed between the two runs makes the pair "not comparable". One case is not told apart: the id does not record where the classname ends (see [Known limits](#known-limits)). Quote the name in the shell: `--predict "Header renders::should show the logo"`. The view prints a name in quotes when it holds a space. A report does not say what it measured, so `--benchmark`, `--revision` and `--baseline-revision` are your statement and the view marks them `(stated)`.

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
| `cases` | Required. Case name to `pass`, `fail` or `skip`. Both runs must list the same names. A case name is one line of printable text, as described above. |
| `instrument` | Optional. Short strings (usually hashes) naming what did the measuring. Every entry must be equal in the two runs, or the pair is refused. A value that is not a string is refused. |
| `labels` | Optional. Short strings shown in the view, such as a model name. They may differ between the two runs. The view marks an attempt whose benchmark, instrument or labels differ from the newest attempt's as `DIFFERENT SETTING`. |
| `candidate_ref` | Optional. The revision that was measured. |
| `uncommitted_edits` | Optional. `true` when the measured tree had edits its revision does not name. |
| `measured_at` | Optional. When the run finished, as `2026-01-31T12:00:00Z`. Without it the file's modification time is used. |
| `source_sha256` | Optional. For a converted document: the hash of the evaluator's own results file. Without it the document itself is hashed. |
| `detail` | Optional. Case name to a share such as `4/5` (digits, a slash, digits), shown after the status as `pass 4/5`. Any other text is refused. |
| `comparison` | Optional, in the run with the change only: `{"rule": "<name>", "regressed": [...]}` when the evaluator has its own rule for what regressed. The view names the rule. A case that did not pass in the baseline and passes now cannot be listed as regressed. |
| `stated_by_author` | Optional. Names of `revision`, `benchmark`, instrument or label entries that a person supplied and the evaluator did not record. In the baseline's document only `revision` has an effect: it marks the baseline revision as stated. |

Unknown keys are refused. Without `comparison`, the log's own rule for what regressed applies (`sim-default`): a pass that no longer passes, a fail that became a skip, or a skip that became a fail. What improved is never the evaluator's to say: a case improved when it did not pass in the baseline and passes now.

### For agents

[`adapters/skill/SKILL.md`](adapters/skill/SKILL.md) is an optional skill that gives an agent the commands above. It does not change how the agent uses its memory.

## About the earlier version and its benchmark

Version 0.1.0 of this package was a broader memory system with directives, a migration from other memory formats, session hooks, an MCP server and a carry between models. Version 0.2.0 removes all of that; see [CHANGELOG.md](CHANGELOG.md).

The 0.1.0 README carried a benchmark table comparing memory arms rendered into a model's prompt. That benchmark measured the removed parts (the `full`, `paper` and problem-only renders, the carry and the quarantine). It says nothing about this version, so the numbers, the evaluation report and the benchmark scripts are no longer in the tree. They remain in the git history at the 0.1.0 commit. This version has no benchmark of its own. The 0.1.0 README also claimed that the tool had replaced a multi-gigabyte memory database and several hundred memory files on a workstation; that replacement was undone and the claim is withdrawn.

## Development

```bash
python3 -m unittest discover -s tests -v
```

MIT licence.
