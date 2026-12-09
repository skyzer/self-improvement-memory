---
name: self-improvement-memory
description: Optional experiment log for a change you are judging with a test. Read earlier attempts at the same problem, write down what the change should fix, then record what the test measured and whether you kept it. Not a memory, and it changes nothing about how you use yours.
---

# Experiment log for test-measured changes

Use this when you are already running a test to judge a change and the outcome is worth leaving for whoever meets the same problem next. That includes a change you dropped. Nothing requires an entry.

This log is separate from your memory. Keep using your memory, notes and instruction files exactly as before. The log holds experiments only, and `sim-mem` writes inside its store directory and nowhere else.

1. Read what was tried: `sim-mem view` (add `--problem <slug>` for one problem). Reuse a problem's slug when your change addresses the same failure.
2. Before you run the test with the change, write down what you expect it to fix:

   ```bash
   sim-mem predict --problem <slug> --what "<the change, in a sentence>" --file <repository/path> --predict <case>
   ```

   It prints the attempt's id. Correct a typo with `sim-mem amend <attempt> ...` or remove the attempt with `sim-mem withdraw <attempt>`; both work only until it is measured.
3. Run the test without the change and with it. Keep both results files.
4. Record the measurement and your decision. One of `--kept` and `--dropped` is required:

   ```bash
   sim-mem measure <attempt> --format junit --results <with-the-change.xml> --baseline <without-it.xml> --dropped --note "<why>"
   ```

   `--format eval-json` (the default) reads the `sim.eval_result.v2` document described in the README. The tool only reads results and never runs a test.

## Reading the view

- `measured` is computed from the two results files. `decided` is what the author said. A kept change is one that stayed in the tree, which is a different fact from one that fixed what it predicted.
- An attempt marked `DIFFERENT SETTING` was measured with another benchmark, instrument or label than the newest one. Reuse its reasoning and measure again before relying on its numbers.
- An attempt marked `PREDICTION WRITTEN AFTER THE RESULTS` describes results its author could already see.
- A dropped attempt tells you what not to repeat. Try that direction again only with new evidence, and open a new problem slug when no existing one explains the failure.
