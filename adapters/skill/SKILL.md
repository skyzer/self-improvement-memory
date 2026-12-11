---
name: wisemem
description: Optional experiment log (Wise Memory — Self-Improvement Memory / wisemem) for changes judged by a test. Query earlier attempts by file or case before editing, write down what the change should fix before running tests, record what the test measured and whether you kept or dropped it, and run read-only checks, audits, tldr summaries or Day-1 git scans. Not an agent memory, and changes nothing about how you use yours.
---

# Wise Memory — Self-Improvement Memory (`wisemem`)

Use this when you are already running a test or eval to judge a change and the outcome is worth leaving for whoever meets the same problem next. That includes a change you dropped. Nothing requires an entry.

This log is separate from your memory and works side by side with **Mem0**, **Honcho**, **Zep / Graphiti**, **Letta**, **Hindsight**, **LangMem**, **Supermemory**, **Cognee**, `claude-mem`, **OpenMemory**, `MEMORY.md`, `AGENTS.md`, or any other memory solution. Keep using your memory, notes and instruction files exactly as before. The core CLI writes only inside its store directory (`./sim-log` or `--store`), and `wisemem scan` is strictly read-only on `--repo` (writing zero files).

1. **Do NOT run manual `wisemem why` on routine edits when tests are already local** (live benchmarks showed manual shell lookups add +23% tokens and +80% shell calls). Instead, rely on zero-noise automatic hooks (`wisemem-agent init --apply`), or run once at session start when `./sim-log` exists:

   ```bash
   wisemem-agent session-start --fail-open
   ```

   This auto-detects your active harness & model (Claude Code, Codex, Gemini CLI, Antigravity, OpenClaw, Hermes, Pi, OpenCode, Goose, Kimi Code, Grok CLI, Cursor, Windsurf, Continue, Aider, or generic model env vars) and prints **nothing** unless you switched models over older kept workarounds or an unresolved regression trap exists. Before editing a flagged file, run `wisemem-agent pre-edit --file <repository/path> --fail-open` (silent unless risk or model drift touches that file). Use `wisemem why --file ... --case ...` only when intentionally investigating history.

2. **Before running the test with the change, write down what you expect it to fix:**

   ```bash
   wisemem predict --problem <slug> --what "<the change, in a sentence>" --file <repository/path> --predict <case>
   ```

   It prints the attempt's id. Correct a typo with `wisemem amend <attempt> ...` or remove an unmeasured attempt with `wisemem withdraw <attempt>`; both work only until it is measured.

3. **Run the test without the change (baseline) and with it. Keep both results files.**

4. **Record the measurement and your decision** (use `wisemem-agent record` to auto-stamp your active harness & model so future model switches are detected automatically, or core `wisemem measure` for store-only recording). One of `--kept` and `--dropped` is required:

   ```bash
   wisemem-agent record <attempt> --format junit --results <with-the-change.xml> --baseline <without-it.xml> --dropped --note "<why>"
   ```

   Supports `--format eval-json` (default), `junit`, `go-test`, and `node-test`. The tool only reads results and never runs a test.

5. **Optional read-only checks and audits:**
   - Check an attempt (or compare an unmeasured attempt against fresh baseline/results files without writing to the store):

     ```bash
     wisemem check <attempt> --fail-on-regression --fail-on-missed
     ```

   - Print a laconic before/after `%` summary of what hurt vs. what worked across the store:

     ```bash
     wisemem tldr
     ```

   - Audit kept attempts against an explicit measured reference attempt (e.g. after a model or benchmark upgrade), plus flagged kept attempts, unmeasured predictions and dropped counts:

     ```bash
     wisemem audit --reference <measured-attempt-id>
     ```

   - Generate a human-review re-verification checklist with shell-quoted `predict` templates (auto-detects your active model when `--reference` is omitted):

     ```bash
     wisemem-agent --store ./sim-log upgrade-plan
     ```

   - If you run Wise Memory via MCP, prefer `wisemem-mcp --store ./sim-log --read-only` for lookup/check/audit workflows.

## Reading the output

- `measured` is computed from the two results files. `decided` is what the author stated. A kept change is one that stayed in the tree, which is a different fact from one that fixed what it predicted.
- `why` and `check` search only the supplied store. Attempts that were never recorded or shared in git will not appear.
- An attempt marked `PREDICTION WRITTEN AFTER THE RESULTS` describes results whose recorded time is earlier than the prediction clock time.
- A dropped attempt shows what an author tried and abandoned, along with what the test measured. Revisit that direction only with new evidence.
