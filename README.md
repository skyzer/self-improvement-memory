# Wise Memory — Self-Improvement Memory (`wisemem`)

**An experiment log for changes that are measured by a test.** Before you run the test, you write down which cases your change should fix. After the run, the log computes what was fixed, missed and regressed against a baseline run, and records whether you kept or dropped the change. A dropped attempt stays in the log, so the next person (or agent) can query what was already tried on the same file, case or problem before starting over.

The shape follows the memory of attempted edits in [arXiv:2611.18856](https://arxiv.org/abs/2611.18856). It is one zero-dependency Python 3.11+ package (`wisemem`) exposing the core CLI (`wisemem`) plus opt-in companion tools for coding-agent hooks (`wisemem-agent`), confined MCP (`wisemem-mcp`), eval & test-runner converters (`wisemem-convert`), model-upgrade planning (`wisemem-agent upgrade-plan`), and self-hosted team sync (`wisemem-server`).

## What You Get on Minute 1 (`wisemem scan` & Zero-Manual `wisemem-agent init`)

Run one read-only command right after installing — **zero files written, zero existing memory touched**:

```bash
pip install -e .
wisemem scan
```

In ~2 seconds on any existing git repository, `wisemem scan` prints:
1. **Your repo's revert & repeat-fix hotspots** (git history signals — clearly labelled as heuristics, not measured evals) showing which files have already been fixed or reverted repeatedly.
2. **Model-ID & prompt-churn commits** showing where model upgrades and prompt tweaks have accumulated.
3. **Auto-detected test runners** (`pytest`, `vitest`, `jest`, `go test`, `node --test`) and the exact 1-line command to attach Wise Memory.

Then wire every installed coding agent on your machine automatically with **zero manual model flags** (dry-run by default; pass `--apply` to write):

```bash
wisemem-agent discover                  # read-only: detects Claude Code, Codex, Gemini CLI, Antigravity, OpenClaw, Hermes, Pi, OpenCode, Goose, Kimi, Grok, Cursor, Windsurf, Continue, Aider & active models
wisemem-agent init --apply              # wires universal AGENTS.md + project-local zero-noise hooks for detected agents
wisemem-agent init --scope both --apply # also wires global hooks (~/.claude, ~/.codex, ~/.gemini) + SKILL.md (OpenClaw, Hermes, Pi, OpenCode, Goose)
```

From that point on, switching between **Claude Code**, **Codex**, **Gemini CLI**, **Antigravity (Gemini Neon)**, **OpenClaw**, **Hermes**, **Pi**, **OpenCode**, **Goose**, **Kimi Code**, **Grok CLI**, **Cursor**, **Windsurf**, **Continue**, **Aider**, or any other model/agent (via generic env vars like `OLLAMA_MODEL`, `OPENROUTER_MODEL`, `DEEPSEEK_MODEL`, `QWEN_MODEL`, `XAI_MODEL`, `AGENT_MODEL`, `LLM_MODEL`, `WISEMEM_MODEL`) works without manual model flags:
- **Automatic model-switch & upgrade detection:** `wisemem-agent record` stamps `(harness, model, effort)` using `--model` / `WISEMEM_MODEL` override → hook stdin `model` payload (when the harness supplies one) → harness/provider env vars → the harness's configured default model in local config (`source: "home-config"`; if an ephemeral in-session `/model` switch neither updates config/env nor passes stdin `model`, pass `--model` or `WISEMEM_MODEL`). When you switch models or harnesses later, `wisemem-agent session-start`, `wisemem-agent pre-edit`, and `wisemem-agent upgrade-plan` (no `--reference` required) detect kept workarounds that carry a different recorded `model` label/instrument and have not yet been re-verified by a strictly later clean kept run under the detected model.
- **Low-noise / risk-only gating by default:** removes routine manual `wisemem why` lookups on unflagged files, and `pre-edit` & `session-start` emit **0 bytes** (`{}` for Gemini JSON hooks) when `./sim-log` is absent or no dropped attempts, audit-flagged kept attempts, or unverified cross-model drift apply (designed directly from the overhead causes measured in the 86-trial benchmark below; the risk-only filter itself has not been separately re-benchmarked).
- **Native hooks vs. skill & instruction-file guidance:** Claude Code (`SessionStart` + `PreToolUse`), Gemini CLI (`BeforeAgent` + `BeforeTool`), and Codex (`SessionStart`) run native hooks automatically; OpenClaw, Hermes, Pi, OpenCode, and Goose get an auto-wired `wisemem/SKILL.md` under their global skills directory; Antigravity, Kimi Code, Grok CLI, Cursor, Windsurf, Continue, Aider, and Codex per-file edits rely on `AGENTS.md` / `GEMINI.md` plus the `Flagged files` index emitted by `session-start` (coverage on skill/instruction-only harnesses depends on the agent following its skill or `AGENTS.md`).
- **Pre-existing red tests vs. new regressions:** `wisemem measure` / `wisemem-agent record` and `wisemem check --fail-on-regression` separate new regressions from already-red tests automatically.
- **Re-runnable agent discovery:** re-running `wisemem-agent init --scope both --apply` after installing a newly supported harness discovers and wires it idempotently.

## Works Alongside Mem0, Honcho, Zep, Letta, Hindsight, LangMem, Supermemory, Cognee, claude-mem, OpenMemory & Any Other Memory Solution

Wise Memory is **not** a replacement for agent memory — it is the **missing experiment-and-decision layer** that sits cleanly beside whatever memory stack you already use:

- **Coexists beside Mem0, Honcho, Zep (Graphiti), Letta (MemGPT), Hindsight, LangMem, Supermemory, Cognee, `claude-mem`, OpenMemory, `MEMORY.md` / `CLAUDE.md` / `AGENTS.md`, and custom memory stores** when given its own `--store` directory (default `./sim-log`; do not point `--store` at another tool's data directory).
- Core `wisemem` writes only inside `--store` (and `wisemem scan` is strictly read-only on `--repo`, writing zero files) — it does not open or modify another memory system's database or instruction files.
- Keeps your memory layer focused on *what happened* (user facts, preferences, peer models, knowledge graphs, session notes), while Wise Memory answers *what changes were tried, what actually fixed or regressed vs. predicted, and why they were kept or dropped*.

| Layer | Examples | Question it answers |
| --- | --- | --- |
| **Memory** | `Mem0`, `Honcho`, `Zep` / `Graphiti`, `Letta` (MemGPT), `Hindsight`, `LangMem`, `Supermemory`, `Cognee`, `claude-mem`, `OpenMemory`, `MEMORY.md` / `CLAUDE.md` / `AGENTS.md` | *What happened?* (user facts, peer models, temporal graphs, preferences, session notes) |
| **Evals & Tests** | `pytest`, `Jest`, `Vitest`, `go test`, `node --test`, `Promptfoo`, `DeepEval`, `Agnost AI`, `Braintrust`, `Langfuse`, `LangSmith` | *Did it pass right now?* (point-in-time pass/fail scoreboard) |
| **Wise Memory** | `wisemem` | *What was tried, did it fix what we predicted, what regressed, and why was it kept or dropped?* |

See [`docs/EXPLAINER.md`](docs/EXPLAINER.md) for full scenarios and [`docs/INTEGRATIONS.md`](docs/INTEGRATIONS.md) for side-by-side coexistence across all 10+ memory ecosystems, coding agents, and eval platforms.

## Before vs. After Wise Memory (86 Live Agent Trials + 10 Real Repos)

Measured across **86 isolated `codex exec` runs** (`gpt-6.1-terra`): **16 trials on 4 real public open-source repos** (>547k combined stars: **OpenClaw**, **FastAPI**, **Pydantic**, **HTTPX** — replaying actual historical reverted PRs with Vitest `--reporter=json` / `pytest`) + **70 trials on 10 Python fixtures**, plus Day-1 `wisemem scan` across **10 real repos** (OpenClaw, FastAPI, Pydantic, HTTPX, **Skysay**, and 5 **Unigox** production services). Runners & saved JSON live in [`benchmarks/`](benchmarks/) and [`docs/BENCHMARK.md`](docs/BENCHMARK.md).

**What hurt or didn't help:**

- **Forcing a manual `wisemem why` shell lookup when all tests are already local** (70-trial bench) → **+23.0% total tokens**, **+80.0% shell calls**, **90% → 80% single-test-run pass**
- **Briefing on textbook CS tasks or well-known public Python OSS issues where the model already passes 100%** → **0pp pass-rate gain** (**+7.5% tokens** on textbook fixtures; **+4.5% tokens** on `fastapi/fastapi#13314`)
- **Prompt briefing alone without a CI gate on OpenClaw (`#213381`, 396k★)** → improved all-trial selected target+regression pass **0/2 (0%, incl. 1 timeout) → 1/2 (50%)** (evaluated-only: `0/1 → 1/2`), **yet 1 of 2 briefed trials still broke `src/templates/bundled-plugin.preflight.test.ts`** — showing why deterministic CI gating (`wisemem check --fail-on-regression`) still matters
- **Git + `MEMORY.md` alone on proprietary held-out CI rules** → **40% pass CI**, **60% fail the tracked regression test**, **20% pass with ≤1 `unittest` command**

**What worked:**

- **Real OpenClaw (`openclaw/openclaw#213381`, 396k★) selected target+regression replay** → **0/2 (0%, incl. 1 timeout) → 1/2 (50%) all-trial pass** (`0/1 → 1/2` evaluated-only), **50% → 100% target pass**, **50% → 0% timeouts**, **-44.4% shell calls (`18 → 10`)**, **-24.2% total tokens (`1.26M → 955k`)**, **-15.5% wall time on completed runs** (`177.8s → 150.2s`; 1 completed baseline vs. 2 treated, baseline timed out on trial 2) (overall across all 16 real-OSS trials: **6/8 (75.0%) → 7/8 (87.5%) all-trial pass**, **6/7 (85.7%) → 7/8 (87.5%) evaluated-only**, **87.5% → 100% target pass**, **-4.7% shell calls**)
- **Pre-edit briefing (curated failure notes) on proprietary held-out CI rules** (70-trial Track 3) → **40% → 100% pass (+60pp)**, **60% → 0% tracked regression-test failures**, **20% → 90% single-test-run passes**, **-19.7% total tokens**, **-33.3% shell calls**, **-9.2% wall time**
- **Pre-edit briefing on local full test suites** (70-trial Track 1) → **90% → 100% single-test-run passes (+10pp)**, **-23.3% shell calls**, **-11.4% output tokens**, **-9.5% total tokens**, **-10.2% wall time**
- **Real public Python OSS token savings on Pydantic (`#13890`, 30k★) & HTTPX (`#2523`, 16k★)** → **-9.1% total tokens** on Pydantic and **-2.2% total tokens** on HTTPX (both 100% pass)
- **Day-1 `wisemem scan` across 10 real repos** ([saved JSON](benchmarks/results/2026-12-10-wisemem-scan-10-repos.json)) → immediately flagged `pydantic/type_adapter.py` as Pydantic's #1 hotspot (3 reverts — exact file of `#13890`), `httpx/_utils.py` as HTTPX's #1 hotspot (exact file of `#2523`), **8 reverts / 1,520 fix commits / 125 model-prompt commits** in OpenClaw's latest 2,000 non-merge commits, **24 reverts / 377 fixes / 157 model-prompt commits** in **Skysay** (`pytest`), and **41 reverts / 2,436 fixes / 55 model-prompt commits** across 5 **Unigox** production repos (auto-detecting `node-test`, `go-test`, `vitest`, and `jest`)

Summarize your own store in this exact format with `wisemem tldr`. See [`docs/BENCHMARK.md`](docs/BENCHMARK.md) for every SHA, full per-repo tables, metric definitions, and honest limitations.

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
| Someone meets the same file or case a month later | Starts from zero and may retry what already failed. | `wisemem why --file ... --case ...` lists recorded kept and dropped attempts in this store. |

## Where it can be used

Anywhere a change is judged by named cases that pass or fail and can be run again:

- **Agent prompts and skills**, judged by replayed conversations or an eval set.
- **A model upgrade**, judged by the same eval set before and after (`wisemem audit --reference <attempt>`).
- **Flaky or failing tests**, judged by the unit-test report.
- **Bug fixes with a regression suite**, in any language whose runner writes JUnit XML.
- **Pull-request CI checks**, via `wisemem check` or the included read-only GitHub Action (`action.yml`).

It does not fit a change with no repeatable test, or a single number such as latency with no cases behind it.

## It sits beside your memory and replaces none of it

This is a log of experiments. It is **not** an agent memory and it does not stand in for **Mem0**, **Honcho**, **Zep / Graphiti**, **Letta**, **Hindsight**, **LangMem**, **Supermemory**, **Cognee**, `claude-mem`, **OpenMemory**, `MEMORY.md`, or any other memory solution.

- **Core CLI (`wisemem`):** writes **only** inside its store directory (`./sim-log` or `--store`), creates that one directory and nothing above it, refuses symlinked store directories or symlinked entries inside the store, makes zero network calls, and reads only the store and the two results files you name in `measure` or `check` (plus read-only git/manifest inspection inside a standalone git repository root when you explicitly run `wisemem scan`, rejecting `.git` files/alternates/config includes and isolating Git from global/system config, parent directories, and network/lazy fetches).
- **No automatic hooks, servers, or migrations:** installing the package installs no hook, starts no server, and touches no existing memory or settings files.
- **Opt-in companion tools:** `wisemem-agent`, `wisemem-mcp`, `wisemem-convert`, `wisemem-server`, and the read-only GitHub Action (`action.yml`) are strictly opt-in and only perform the explicit actions you invoke (see the authority matrix in [`docs/INTEGRATIONS.md`](docs/INTEGRATIONS.md)).

A test in this repository (`NothingOutsideTheStoreTest`) runs every core CLI subcommand (success and refusal) with a fixture home directory full of memory and settings files (`MEMORY.md`, `CLAUDE.md`, `AGENTS.md`, agent settings, MCP configuration) and checks that every file under that home is byte-identical afterwards and that nothing was added outside the store. [Known limits](#known-limits) says what that test cannot show.

## Quickstart

Requires Python 3.11 or newer.

```bash
pip install -e .
wisemem scan  # Day-1 read-only git risk & runner scan (writes nothing)
```

**1. Before editing, check what was already recorded for that file or case.**

```bash
wisemem why --file src/client/retry.py --case tests.test_retry.RetryTest::test_timeout_is_retried
```

**2. Before you run the test, write down what the change should fix.**

```bash
wisemem predict --problem retry-gives-up-early \
  --what "Retry on a timeout as well as on a 503" \
  --file src/client/retry.py \
  --predict tests.test_retry.RetryTest::test_timeout_is_retried
```

It prints the attempt's id. `--problem` is a slug shared by every attempt at the same problem.

**3. Run your test twice: without the change (the baseline) and with it.**

**4. Record what was measured and what you decided.** One of `--kept` and `--dropped` is required.

```bash
wisemem measure <attempt> --format junit \
  --results with-the-change.xml --baseline without-it.xml \
  --dropped --note "fixed the timeout case but broke the 503 case"
```

**5. Read the log.**

```bash
wisemem view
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

A typo in a prediction is corrected with `wisemem amend <attempt> --predict <case>` or removed with `wisemem withdraw <attempt>`, as long as the attempt is not measured.

The store is `./sim-log` unless you pass `--store <directory>`. Commit it with your code.

## Querying, Checking and Auditing (Read-Only)

All three commands below are strictly read-only and support `--output text|markdown|json`.

### `why` — Targeted lookup before editing (`sim.why.v1`)

```bash
wisemem why --file src/client/retry.py --case tests.test_retry.RetryTest::test_timeout_is_retried --output text
```

- Requires at least one of `--file`, `--case` or `--problem`; validates all selectors before reading the store.
- Matches attempts where **any** supplied selector matches (OR across selectors). Case matching checks `predicted` and (when measured) `fixed`, `missed`, `already_passing`, `regressed` and `also_improved` using exact case names.
- Groups matches chronologically into **Kept by author**, **Dropped by author** and **Not measured**, printing exact `matched_on` reasons for each attempt. Missing or empty stores return an empty successful result (`exit 0`).

### `check` — Read-only attempt check & CI policy gates (`sim.check.v1`)

```bash
# Check a recorded attempt in the store
wisemem check <attempt> --fail-on-regression --fail-on-kept-without-fix

# Live read-only CI check of an unmeasured attempt against fresh results (writes nothing to the store)
wisemem check <attempt> --format junit --results pr.xml --baseline base.xml \
  --fail-on-regression --fail-on-missed --output markdown
```

- **Three explicit `evidence_state` values:**
  - `recorded`: attempt is measured in the store (`recorded_in_store: true`, `decided` present).
  - `live`: unmeasured attempt compared in memory against `--results` and `--baseline` (`recorded_in_store: false`, `decided: null`; input SHA-256 hashes, full setting and time source are included).
  - `unmeasured`: unmeasured attempt with no `--results`/`--baseline` (`measured: null`, `decided: null`, summary counts `null` rather than `0`).
- **Policy gates and exit codes:**
  - `0`: valid check completed and all enabled gates passed.
  - `1`: valid check completed and one or more enabled gates failed (stdout still emits the full text, Markdown or JSON document).
  - `2`: error (stderr only) — missing attempt, malformed store, invalid flags, live inputs supplied for an already-measured attempt, or an inapplicable gate.
  - `--fail-on-regression`, `--fail-on-missed` and `--fail-on-late-prediction` require measurement evidence (`recorded` or `live`); on an `unmeasured` attempt they exit `2` instead of silently passing.
  - `--fail-on-kept-without-fix` requires a recorded decision (`recorded`); on `live` or `unmeasured` attempts it exits `2`.
  - `--fail-on-unmeasured` exits `1` when `evidence_state` is `unmeasured` and passes when `recorded` or `live`.
- **Related attempts:** lists other attempts in the store overlapping the target's problem, files or case set, labeled `earlier`, `later` or `same_timestamp` by `predicted_at` (never inventing order from random IDs when timestamps tie) with their author decision and exact `matched_on` fields. Overlap is informational only and never blocks a gate.

### `audit` — Explicit-reference setting drift & store health (`sim.audit.v1`)

```bash
wisemem audit --reference <measured-attempt-id> [--evaluator <id>] [--output text|markdown|json]
```

- Lists are non-exclusive (one kept attempt can appear in both `different_setting` and `flagged_kept`):
  - `different_setting`: `null` when `--reference` is omitted (drift is reported as unknown rather than guessing a "newest" model); when `--reference <id>` is provided, compares `evaluator`, `benchmark`, `instrument` and `labels` as separate namespaces against that measured reference attempt.
  - `flagged_kept`: kept attempts with `kept_without_fix`, `has_regressions`, `prediction_written_after_results` or `uncommitted_edits`.
  - `unmeasured`: unmeasured predictions reported separately with `evaluator: null` (not filtered out by `--evaluator` because unmeasured attempts have no evaluator).
  - `dropped_by_problem`: dropped attempt counts and IDs grouped by problem slug.

### `tldr` — Laconic before/after `%` & metric delta summary (`sim.tldr.v1`)

```bash
wisemem tldr [--problem <slug>] [--file <path>] [--case <case>] [--evaluator <id>] [--output text|markdown|json]
```

```text
tldr (3 measured attempt(s)):

What hurt or didn't help:
• "Double-check your work" -> 50% -> 50% (0pp), 0/1 fixed, +23% cost_usd (dropped)
• "Aggressive timeout tweak" -> 50% -> 50% (0pp), 1 regressed (kept, regressed)

What worked:
- "Give goal, why, and exit criteria" -> 50% -> 100% (+50pp), 2/2 fixed, -15% cost_usd (kept)

measured = baseline vs. results in this store; kept/dropped = stated by author.
audit with: wisemem audit
```

- Splits measured attempts honestly into **What hurt or didn't help** (dropped attempts, kept attempts with regressions, or kept attempts with 0 predicted fixes) and **What worked** (kept attempts with `>= 1` predicted fix and `0` regressions).
- Computes exact `before% -> after% (±pp)` pass-rate deltas whenever `before_counts` is recorded (all v0.5.0+ measurements; legacy pre-0.5.0 attempts without `before_counts` show `after% pass` conservatively without guessing) plus `%` deltas for any optional run `metrics` (`cost_usd`, `tokens`, `latency_ms`, etc.) present in both baseline and candidate `sim.eval_result.v2` files.

### `scan` — Day-1 read-only git risk & runner scan (`sim.scan.v1`)

```bash
wisemem scan [--repo .] [--max-commits 1000] [--top 10] [--output text|markdown|json]
```

- Strictly read-only: writes zero files anywhere (does not create `./sim-log`), makes zero network calls, and never opens `MEMORY.md`, `CLAUDE.md`, `AGENTS.md`, or `$HOME`.
- Inspects non-merge git commit history inside `--repo` for reverts/rollbacks, repeat-fix file hotspots (excluding lockfiles), and model/prompt-churn commits, detects installed test runners (`pytest`, `unittest`, `vitest`, `jest`, `go-test`, `node-test`), and prints tailored copy-paste setup steps. Explicitly labelled as git history heuristics, never measured evaluations.

### GitHub Action (`action.yml`)

A read-only composite GitHub Action runs `wisemem check` in Python isolated mode (`python3 -I -B`) strictly from `$GITHUB_ACTION_PATH/src` with environment-variable inputs and appends the escaped Markdown report to `$GITHUB_STEP_SUMMARY`. See [`docs/examples/wisemem-pr-check.yml`](docs/examples/wisemem-pr-check.yml).

- **Provenance boundary:** the Action compares only the two report files your workflow supplies; it does not prove which commits produced them or prevent file modification times from changing during artifact transfer.

## Versioned JSON Output Schemas

Each read-only command emits one JSON object on stdout when `--output json` is set (on both exit `0` and gate exit `1`; exit `2` writes diagnostics to stderr only). Additive optional fields bump minor versions only if backwards-compatible; breaking key/type changes increment the schema version.

| Schema | Command | Top-level keys |
| --- | --- | --- |
| `sim.why.v1` | `wisemem why` | `schema`, `query` (`problem`, `files`, `cases`), `total_attempts_in_store`, `matched_count`, `kept`, `dropped`, `unmeasured` |
| `sim.check.v1` | `wisemem check` | `schema`, `attempt`, `evidence_state`, `recorded_in_store`, `summary`, `measured`, `decided`, `flags`, `gates` (`passed`, `checks`), `related_attempts` |
| `sim.audit.v1` | `wisemem audit` | `schema`, `evaluator_filter`, `counts`, `reference`, `different_setting`, `flagged_kept`, `unmeasured`, `dropped_by_problem` |
| `sim.tldr.v1` | `wisemem tldr` | `schema`, `query`, `counts`, `what_hurt_or_did_not_help`, `what_worked` |
| `sim.scan.v1` | `wisemem scan` | `schema`, `repo`, `read_only`, `note`, `window`, `counts`, `detected_runners`, `hotspots`, `recent_reverts`, `next_steps` |
| `sim.pre_edit.v1` | `wisemem-agent pre-edit` | `schema`, `mode`, `runtime`, `files`, `matched_count`, `risk_count`, `context`, `why` |
| `sim.session_start.v1` | `wisemem-agent session-start` | `schema`, `runtime`, `store_exists`, `model_switch_detected`, `model_drift`, `unresolved_dropped_traps`, `flagged_files`, `flagged_files_truncated`, `context` |
| `sim.discover.v1` | `wisemem-agent discover` | `schema`, `runtime`, `repo_root`, `installed_agents`, `unwired_installed_agents`, `agents`, `project_instruction_files` |
| `sim.init.v1` | `wisemem-agent init` | `schema`, `scope`, `applied`, `store`, `runtime`, `installed_agents`, `actions` |
| `sim.sync.v1` | `wisemem-agent sync` | `schema`, `remote`, `direction`, `dry_run`, `note`, `pushed`, `pulled`, `upgraded_remote`, `upgraded_local`, `unchanged`, `conflicts`, `ok` |
| `sim.upgrade_plan.v1` | `wisemem-agent upgrade-plan` | `schema`, `store`, `evaluator_filter`, `reference`, `counts`, `unique_files`, `unique_fixed_cases`, `different_setting_from_reference`, `command_templates`, `flagged_kept_for_human_review` |

## Opt-In Companion Tools (zero external dependencies)

All companion tools reuse the core `wisemem` contracts and stdlib only. None run unless you explicitly invoke or configure them.

### Coding-Agent Hooks & Model-Upgrade Workbench (`wisemem-agent`)

```bash
# 1. Print (do not write) opt-in hook, MCP, AGENTS.md, or SKILL.md configs
wisemem-agent --store ./sim-log hook-config --target claude-code
wisemem-agent --store ./sim-log hook-config --target codex
wisemem-agent --store ./sim-log hook-config --target skill-md

# 2. Read-only risk-only pre-edit / session-start checks (0 bytes when clean)
wisemem-agent --store ./sim-log session-start --fail-open
wisemem-agent --store ./sim-log pre-edit --file src/client/retry.py --fail-open

# 3. Record test-measured outcomes with automatic (harness, model, effort) stamping
wisemem-agent --store ./sim-log record <attempt-id> --format junit \
  --results after.xml --baseline before.xml --kept --note "fixed retry timeout"

# 4. Model-upgrade re-verification checklist (auto-detects active model if --reference is omitted)
wisemem-agent --store ./sim-log upgrade-plan --output markdown

# 5. Additive bidirectional sync with a wisemem-server remote
WISEMEM_TOKEN="$WISEMEM_WRITE_TOKEN" wisemem-agent --store ./sim-log sync --remote https://wisemem.internal.example
```

### Stdio MCP Server (`wisemem-mcp`)

```bash
# Recommended read-only mode for coding agents (enforced at dispatch)
wisemem-mcp --store ./sim-log --read-only
```

Path-based result/baseline file reads are **disabled by default**; callers can pass bounded inline `results_doc`/`baseline_doc` objects (`results_doc` requires explicit UTC `measured_at`), or operators can explicitly opt into confined path reads with `--allow-results-dir <dir>`.

### Eval & Test-Runner Converters (`wisemem-convert`)

Convert exported `case-map` JSON, `rows` JSON/JSONL, `csv` files (from Agnost AI, Braintrust, Langfuse, LangSmith, or custom harnesses), **`go-test` (`go test -json` NDJSON, including `-count=N` flaky share details)**, or **`node-test` (`node --test --test-reporter=tap`)** into strict, validated `sim.eval_result.v2` documents with raw `source_sha256` and optional `--metric KEY=NUM`:

```bash
wisemem-convert rows --input export.jsonl --output candidate.eval.json \
  --evaluator-id replay --benchmark-id voice-pack-v1 \
  --case-field case_id --passed-field passed --measured-at 2026-04-12T10:30:00Z

go test -json ./... > after.jsonl
wisemem-convert go-test --input after.jsonl --output after.eval.json \
  --evaluator-id go-test --benchmark-id backend

node --test --test-reporter=tap > after.tap
wisemem-convert node-test --input after.tap --output after.eval.json \
  --evaluator-id node-test --benchmark-id frontend
```

### Self-Hosted Team Server & Read-Only Web Timeline UI (`wisemem-server`)

```bash
export WISEMEM_WRITE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')"
export WISEMEM_READ_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')"
wisemem-server --store ./sim-log --host 127.0.0.1 --port 8765
```

Exposes paginated `GET /v1/attempts`, conditional `ETag`/`If-Match`/`If-None-Match` `PUT /v1/attempts/<id>`, read-only `GET /v1/why`, `GET /v1/check/<id>`, `GET /v1/audit`, `POST /v1/pr-files-why`, HMAC-SHA256 `POST /v1/webhook/github`, `/healthz`, and an XSS-escaped read-only HTML timeline at `GET /`. Includes a non-root [`Dockerfile`](Dockerfile) and full deployment guide in [`docs/SELF_HOSTING.md`](docs/SELF_HOSTING.md). See [`docs/INTEGRATIONS.md`](docs/INTEGRATIONS.md) for all integration recipes.

## What you can rely on

- **Measured and decided are separate.** `measured` is computed from the two results files. `decided` is what the author said they did. The view says so when a change was kept although nothing predicted was fixed, or although something regressed.
- **A run that cannot be compared is refused, not recorded.** The two runs must ask the same cases with the same evaluator, benchmark and instrument, and each must have measured something. A refused measurement leaves the attempt unmeasured.
- **An attempt is measured once.** A second run of the same change is a new attempt. A measured attempt cannot be amended or withdrawn.
- **The order of prediction and measurement is recorded, not enforced.** Both are clock times. When the results are older than the prediction, the view and check say `PREDICTION WRITTEN AFTER THE RESULTS`. Amending a prediction resets its time. Nothing stops anyone from editing a file or its time, and copied files can change file mtime, so read timing (and `--fail-on-late-prediction`) as a clock-based indicator, not cryptographic proof.
- **The store keeps what it is given.** Case names, statuses, hashes, short labels and your own text (`--problem`, `--what`, `--file`, `--note`) are written with no check of their content (free text has its white space collapsed, and `--file` its slashes made forward). Put no secret in them, and read an attempt file before you publish it.
- **No message text is copied from a results file.** From a JUnit report only test names and statuses are read. From an evaluation document only the keys in the table below are read: per case that is a status and an optional share such as `4/5`. `instrument` and `labels` are short strings the evaluator chooses.
- **A name is taken exactly as written, or refused.** A case name is any one line of printable text, 1 to 300 characters, with no white space at either end: `tests.test_retry::test_waits`, `Header renders::should show the logo`, `test_get[GET /users]`. It is never trimmed or rewritten, in a report, in an evaluation document, in `--predict` or in `--case`. Ids and keys (the evaluator, the benchmark, a revision, a rule name, instrument and label keys) are plain identifiers: letters, digits and `_ . : / @ # [ ] ( ) = , + -`, with no spaces.
- **One file per attempt.** Files are named by date and a random id, and there is no counter or index. Two git branches that each add an attempt add two files and merge without a conflict.
- **Every file in the store is an attempt.** Any other file, directory or symbolic link in the store (or a symlinked store directory) is an error that names the entry, because a skipped entry would be an attempt nobody can see.

What counts as fixed: a predicted case is `fixed` when it did not pass in the baseline and passes with the change. One that passed in both runs is `already passing`. One that does not pass with the change is `missed`. These are read from the statuses of the two runs and from nothing else. An evaluator's own rule can decide only what `regressed`.

### Known limits

- **Queries search only the supplied store.** An attempt that was dropped after a local `git reset` without being recorded and shared in the store is not visible to teammates or later sessions.
- **Two commands at the same moment.** On POSIX systems, reads and writes hold an exclusive `flock` on the store directory file descriptor (with no extra lock file on disk) so local concurrent `measure`, `amend` and `withdraw` calls do not overwrite or delete a newly measured attempt. On non-POSIX systems or network filesystems without working `flock`, two concurrent processes can still race.
- **Times have one-second resolution.** A prediction written in the same second as the results is not flagged as written after them. File mtimes (used by JUnit and eval-json without `measured_at`) can change when files are copied or downloaded as CI artifacts.
- **A JUnit id does not record where the classname ends.** `classname::name` is joined as written. A report that lists the same id twice is refused; two reports in which a test moved between class and name around a `::` are not told apart.
- **A label or instrument key named `baseline_revision`.** When a results document has such a key and lists it in `stated_by_author`, the view and check also mark the baseline revision `(stated)`.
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
| `comparison` | Optional, in the run with the change only: `{"rule": "<name>", "regressed": [...]}` when the evaluator has its own rule for what regressed. The view names the rule (`sim-default` is reserved for the log's built-in rule and cannot be supplied by an evaluator). A case that did not pass in the baseline and passes now cannot be listed as regressed. |
| `stated_by_author` | Optional. Names of `revision`, `benchmark`, instrument or label entries that a person supplied and the evaluator did not record. In the baseline's document only `revision` has an effect: it marks the baseline revision as stated. |
| `metrics` | Optional. Mapping of up to 20 plain-identifier run metrics (e.g. `{"cost_usd": 1.23, "tokens": 18500, "latency_ms": 420}`) to finite non-negative numbers. Common keys present in both baseline and candidate are recorded on the attempt and surfaced as `%` deltas in `wisemem view` and `wisemem tldr`. |

Unknown keys are refused. Without `comparison`, the log's own rule for what regressed applies (`sim-default`): a pass that no longer passes, a fail that became a skip, or a skip that became a fail. What improved is never the evaluator's to say: a case improved when it did not pass in the baseline and passes now.

### For agents

[`adapters/skill/SKILL.md`](adapters/skill/SKILL.md) is an optional skill that gives an agent the `why` / `predict` / `measure` / `check` / `audit` workflow. For automated pre-edit lookup or MCP tool access, see [`docs/INTEGRATIONS.md`](docs/INTEGRATIONS.md). None of these touch or replace your existing memory (Mem0, Honcho, Zep, Letta, `claude-mem`, `MEMORY.md`, etc.).

## Release History & Withdrawn 0.1.0 Benchmark

Wise Memory `1.0.0` is the first stable release of the store-only experiment log (`wisemem`) paired with opt-in, zero-dependency companion tooling (`wisemem-agent`, `wisemem-mcp`, `wisemem-convert`, `wisemem-server`). Early pre-release `0.1.0` shipped a broader memory-replacement prototype and an older benchmark table (`full`, `paper`, carry, quarantine) plus a workstation database-replacement claim; those features and `0.1.0` numbers remain permanently withdrawn (visible only at the `0.1.0` commit in git history). All current benchmark numbers in this README come exclusively from the open, reproducible 86-trial + 10-repo suite in [`docs/BENCHMARK.md`](docs/BENCHMARK.md). See [`CHANGELOG.md`](CHANGELOG.md) for the complete changelog.

## Development

```bash
python3 -m unittest discover -s tests -v
```

MIT licence.
