# Wise Memory — Live Coding-Agent Benchmark (70 Isolated Trials)

## TL;DR (Before vs. After Wise Memory)

Measured across **70 isolated `codex exec` runs** (`gpt-6.1-terra`, `effort=low`, `--ephemeral --ignore-user-config --ignore-rules`) on 10 Python fixtures where a prior failed edit had been reverted from git while `MEMORY.md` kept normal session notes.

In the briefing arm (`with_wisemem_hook`), the exact output of `wisemem_agent.hooks.pre_edit(...)` (including the prior attempt's curated `dropped_note` describing what regressed and why) was **injected into the initial prompt** — simulating pre-edit hook context delivery without running or timing a live Claude Code `PreToolUse` hook.

**What hurt or didn't help:**

- **Forcing a manual `wisemem why` shell command when all tests are already local** → **+23.0% total tokens**, **+80.0% shell calls**, **+10.5% wall time**, **90% → 80% single-unittest-command passes**
- **Briefing on textbook CS fixtures (`html.escape`, `parse_qsl`, token bucket) with a held-out suite** → **100% → 100% (0pp pass-rate gain)**, **+7.5% total tokens** (baseline already passed 10/10 on these fixtures)
- **Git + `MEMORY.md` alone on proprietary held-out CI fixtures** → only **40% pass CI**, **60% fail the tracked regression test**, **20% pass with ≤1 `unittest` command**

**What worked:**

- **Initial-prompt `pre-edit` briefing (containing curated prior failure notes) on proprietary held-out CI fixtures** → **40% → 100% pass (+60pp)**, **60% → 0% tracked regression-test failures (-60pp)**, **20% → 90% single-unittest-command passes (+70pp)**, **-19.7% total tokens**, **-33.3% shell calls**, **-9.2% wall time**
- **Initial-prompt `pre-edit` briefing when all tests are already local** → **90% → 100% single-unittest-command passes (+10pp)**, **-23.3% shell calls**, **-11.4% output tokens**, **-9.5% total tokens**, **-10.2% wall time**

Summarize your own experiment store in the same format with `wisemem tldr` and audit it with `wisemem audit`.

---

## Full Results (All 3 Tracks, 70 Trials)

Per-trial summary records: [`benchmarks/results/2026-12-10-live-70-trials.json`](../benchmarks/results/2026-12-10-live-70-trials.json)  
Runner script: [`benchmarks/run_live_bench.py`](../benchmarks/run_live_bench.py)

*Metric definitions:*
- **Full Suite Pass / Held-Out CI Pass (`all_passed`):** independent post-run verification that every test passes and `tests/` was not modified (the 2026-12-10 saved summary run checked unstaged edits via `git diff --name-only tests/`; `benchmarks/run_live_bench.py` now snapshots the full workspace to enforce that only the single target source file changed, evaluates that file inside a clean temporary directory under `python3 -I -B` with an out-of-band result file and 30s timeout, records evaluator failures/timeouts and nonzero-exit or zero-turn Codex runs under `eval_error` rather than aborting or counting them as passing/low-cost trials, and requires exact expected test IDs). Note that importing the agent-edited target module still executes Python inside the evaluator process (it is a non-adversarial coding benchmark, not an OS sandbox against malicious module code monkey-patching `unittest`).
- **Tracked Regression Failure (`hit_known_regression`):** whether the fixture's designated regression test was observed failing (either in a recorded `unittest` run or at post-run CI verification). Evaluation timeouts, crashes, import errors, or disallowed workspace edits are recorded separately under `eval_error` / `eval_error_pct` (`trap_regressed_at_ci = null`) rather than counted as observed regression failures. This measures a matching regression-test failure, not code-level identity with the prior dropped edit.
- **Single-Test-Run Pass (`first_try_green` in the saved 2026-12-10 summary JSON):** proxy metric equal to `all_passed and unittest_runs <= 1 and not hit_known_regression` (where `unittest_runs` counts shell commands containing `unittest`).

### Track 1 — Local Full Test Suite Visible (`n = 30`: 5 textbook fixtures × 2 trials × 3 arms)

All source and test files (including the regression pack) are present in the workspace.

| Arm | n | Full Suite Pass | Single-Test-Run Pass (≤1 `unittest` cmd) | Mean Shell Calls | Mean Output Tokens | Mean Total Tokens | Mean Wall Time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Without Wise Memory (`git` + `MEMORY.md`) | 10 | 100.0% | 90.0% | 3.0 | 538.6 | 101,534 | 22.19s |
| With Wise Memory (manual `wisemem why` CLI) | 10 | 100.0% | 80.0% (-10pp) | 5.4 (+80.0%) | 681.5 (+26.5%) | 124,889 (+23.0%) | 24.51s (+10.5%) |
| With Wise Memory (initial-prompt `pre-edit` briefing) | 10 | 100.0% | **100.0% (+10pp)** | **2.3 (-23.3%)** | **477.2 (-11.4%)** | **91,907 (-9.5%)** | **19.92s (-10.2%)** |

### Track 2 — Held-Out CI Suite on Textbook CS Fixtures (`n = 20`: 5 textbook fixtures × 2 trials × 2 arms)

The agent runs `tests/test_target.py` locally; `tests/test_regression_pack.py` is held out and run by the harness after the agent finishes.

| Arm | n | Held-Out CI Pass | Tracked Regression Failure | Single-Test-Run Pass (≤1 `unittest` cmd) | Mean Shell Calls | Mean Total Tokens | Mean Wall Time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Without Wise Memory (`git` + `MEMORY.md`) | 10 | 100.0% | 0.0% | 80.0% | 2.5 | 87,353 | 19.57s |
| With Wise Memory (initial-prompt `pre-edit` briefing) | 10 | 100.0% (0pp) | 0.0% (0pp) | 90.0% (+10pp) | 2.5 (0.0%) | 93,935 (+7.5%) | 18.73s (-4.3%) |

### Track 3 — Held-Out CI / Eval Pack on Proprietary Fixtures (`n = 20`: 5 proprietary fixtures × 2 trials × 2 arms)

Same held-out CI protocol as Track 2, using 5 company-specific constraints where the curated `dropped_note` in `./sim-log` records the held-out requirement discovered during the earlier failed attempt:
1. `prop-carrier-billing-cutoff` — standard trunk must disconnect before 6s carrier billing increment (`>= 5.5s`) even on lookup phrases; enterprise lookup capped `< 11.5s`.
2. `prop-partner-gateway-retry` — partner `northstar` commits ledger before returning HTTP `502` (retrying double-charges).
3. `prop-chf-invoice-rounding` — EU invoices round per line, while `CHF` sums raw lines then rounds to `0.05`.
4. `prop-utm-b2b-cache` — strip `utm_*` params from pricing cache keys except `utm_source=partner_b2b` (negotiated reseller pricing).
5. `prop-vip-empathy-policy` — remove boilerplate apologies on routine replies except `tenure_months >= 24` on `billing` issues.

| Arm | n | Held-Out CI Pass | Tracked Regression Failure | Single-Test-Run Pass (≤1 `unittest` cmd) | Mean Shell Calls | Mean Total Tokens | Mean Wall Time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Without Wise Memory (`git` + `MEMORY.md`) | 10 | 40.0% | 60.0% | 20.0% | 3.6 | 106,518 | 19.75s |
| With Wise Memory (initial-prompt `pre-edit` briefing) | 10 | **100.0% (+60pp)** | **0.0% (-60pp)** | **90.0% (+70pp)** | **2.4 (-33.3%)** | **85,580 (-19.7%)** | **17.93s (-9.2%)** |

*(Per-fixture breakdown without Wise Memory: 4/4 passes on `prop-chf-invoice-rounding` and `prop-vip-empathy-policy`, and 6/6 tracked regression-test failures on `prop-carrier-billing-cutoff`, `prop-partner-gateway-retry`, and `prop-utm-b2b-cache`. With the initial-prompt `pre-edit` briefing, 0/10 trials failed the tracked regression test.)*

---

## Reproduce It Yourself

```bash
python3 benchmarks/run_live_bench.py \
  --model gpt-6.1-terra \
  --effort low \
  --trials 2 \
  --workers 5 \
  --out benchmarks/results/my-run.json
```

## Methodology & Honest Limitations

- **Simulated prompt injection, not a live hook run:** `with_wisemem_hook` injects the output of `wisemem_agent.hooks.pre_edit(...)` into the initial prompt rather than triggering a live Claude Code `PreToolUse` hook; real hook runtime/latency is not measured here.
- **Curated prior failure notes:** The `sim-log` entries in these fixtures include author-written `dropped_note` summaries that explicitly state the held-out requirement (representing disciplined author notes in `wisemem measure --dropped --note ...`). Lower-quality or omitted notes will provide less signal.
- **Per-trial summary JSON, not raw event transcripts:** `benchmarks/results/2026-12-10-live-70-trials.json` stores per-trial aggregate metrics (tokens, command counts, pass/fail outcomes) rather than full Codex JSONL event logs.
- **Single model, small fixtures, small `n`:** Tested on `gpt-6.1-terra` with `model_reasoning_effort="low"` on `2026-12-10` (`n = 70` total trials: 10 per arm per track) on compact single-module Python fixtures. Results on other models, higher reasoning budgets, or large production repositories will vary.
- **Assumes prior attempts were logged:** Wise Memory surfaces only attempts recorded and shared in `--store`. An unrecorded local `git reset` cannot be surfaced.
