# Wise Memory — Empirical Benchmarks (86 Live Agent Trials + 10 Real Repos)

## TL;DR (Before vs. After Wise Memory)

Measured across **86 isolated `codex exec` runs** (`gpt-6.1-terra`, `--ephemeral --ignore-user-config --ignore-rules`) — **16 trials on 4 real public open-source repos** (>547k combined stars: **OpenClaw**, **FastAPI**, **Pydantic**, **HTTPX** — replaying actual historical reverted PRs with Vitest `--reporter=json` / `pytest`) + **70 trials on 10 Python fixtures** — plus Day-1 `wisemem scan` across **10 real repos** (OpenClaw, FastAPI, Pydantic, HTTPX, **Skysay**, and 5 **Unigox** production services).

In all briefing arms (`with_wisemem` / `with_wisemem_hook`), the exact output of `wisemem_agent.hooks.pre_edit(...)` (including the prior attempt's `dropped_note` describing what regressed and why) was **injected into the initial prompt** — simulating pre-edit hook context delivery without timing a live Claude Code `PreToolUse` hook.

**What hurt or didn't help:**

- **Forcing a manual `wisemem why` shell command when all tests are already local** (70-trial Track 1) → **+23.0% total tokens**, **+80.0% shell calls**, **+10.5% wall time**, **90% → 80% single-unittest-command passes**
- **Briefing on textbook CS tasks or well-known public Python OSS issues where the model already passes 100%** → **0pp pass-rate gain** (**+7.5% total tokens** on textbook CS fixtures; **+4.5% tokens** on `fastapi/fastapi#13314`)
- **Passive `pre-edit` briefing alone without a CI gate on OpenClaw (`#213381`)** → improved all-trial selected-check success from **0/2 (0%, incl. 1 timeout) → 1/2 (50%)** (evaluated-only: `0/1 → 1/2`), **yet 1 of 2 briefed trials still broke `src/templates/bundled-plugin.preflight.test.ts`** — proving prompt hints help but cannot replace a deterministic CI gate (`wisemem check --fail-on-regression`)
- **Git + `MEMORY.md` alone on proprietary held-out CI fixtures** (70-trial Track 3) → only **40% pass CI**, **60% fail the tracked regression test**, **20% pass with ≤1 `unittest` command**

**What worked:**

- **Real OpenClaw (`openclaw/openclaw#213381`, 396k★) selected target+regression replay** → **0/2 (0%, incl. 1 timeout) → 1/2 (50%) all-trial pass** (`0/1 → 1/2` evaluated-only), **50% → 100% target pass (+50pp)**, **50% → 0% timeouts**, **-44.4% shell calls (`18 → 10`)**, **-24.2% total tokens (`1.26M → 955k`)**, **-15.5% wall time (`177.8s → 150.2s`)** on completed runs (overall across all 16 real-OSS trials: **6/8 (75.0%) → 7/8 (87.5%) all-trial pass**; **6/7 (85.7%) → 7/8 (87.5%) evaluated-only**; **87.5% → 100% target pass**; **-4.7% shell calls**)
- **Pre-edit briefing (curated failure notes) on proprietary held-out CI fixtures** (70-trial Track 3) → **40% → 100% pass (+60pp)**, **60% → 0% tracked regression-test failures (-60pp)**, **20% → 90% single-unittest-command passes (+70pp)**, **-19.7% total tokens**, **-33.3% shell calls**, **-9.2% wall time**
- **Pre-edit briefing when all tests are already local** (70-trial Track 1) → **90% → 100% single-unittest-command passes (+10pp)**, **-23.3% shell calls**, **-11.4% output tokens**, **-9.5% total tokens**, **-10.2% wall time**
- **Real public Python OSS token savings on Pydantic (`#13890`, 30k★) & HTTPX (`#2523`, 16k★)** → **-9.1% total tokens** on Pydantic and **-2.2% total tokens** on HTTPX (both 100% pass)
- **Day-1 `wisemem scan` across 10 real repos** ([`2026-12-10-wisemem-scan-10-repos.json`](../benchmarks/results/2026-12-10-wisemem-scan-10-repos.json)) → flagged `pydantic/type_adapter.py` as Pydantic's #1 hotspot (3 reverts — exact file of `#13890`), `httpx/_utils.py` as HTTPX's #1 hotspot (exact file of `#2523`), **8 reverts / 1,520 fix commits / 125 model-prompt commits** in OpenClaw's latest 2,000 non-merge commits, **24 reverts / 377 fixes / 157 model-prompt commits** in **Skysay** (`pytest`), and **41 reverts / 2,436 fixes / 55 model-prompt commits** across 5 **Unigox** production repos (auto-detecting `node-test`, `go-test`, `vitest`, and `jest`)

Summarize your own experiment store in the same format with `wisemem tldr` and audit it with `wisemem audit`.

---

## Part 1 — Real Public Open-Source Reverted PRs (16 Live Codex Trials)

- Runner script: [`benchmarks/run_real_oss_bench.py`](../benchmarks/run_real_oss_bench.py)
- Saved 16-trial A/B results: [`benchmarks/results/2026-12-10-real-oss-16-trials.json`](../benchmarks/results/2026-12-10-real-oss-16-trials.json)

Each case starts from the **exact real GitHub parent commit** right before a historically reverted PR inside an isolated temporary checkout (leaving cached checkouts untouched), runs ONLY the **selected target test file plus the designated held-out regression test file** (not the repository's entire CI pipeline) via the repo's real test runner (OpenClaw Vitest with `--reporter=json --outputFile=...` or `pytest`), and compares `without_wisemem` against `with_wisemem` (`gpt-6.1-terra`, `effort=medium`, `n = 2` trials per arm per repo). Because `all_passed` divides by all trials (including unevaluated timeouts), the table reports **All-Trial Selected-Check Pass**, **Evaluated-Only Pass**, and **Eval/Timeout Error** separately:

| Real Repo (GitHub Stars) | Reverted PR → Revert PR | Arm | n (eval) | Target Pass | All-Trial Selected-Check Pass | Evaluated-Only Pass | Regressed (Evaluated) | Eval/Timeout Error | Mean Shell Calls | Mean Total Tokens | Mean Wall Time |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`openclaw/openclaw`** (396k★) | `#213381` (`386791c6db`) → `#213645` (`ebc175803a`) | Without Wise Memory | 2 (1) | 50.0% (1/2) | 0.0% (0/2) | 0.0% (0/1) | 1/1 (50% all) | 50.0% (`300s` timeout) | 18.0 | 1,259,809 | 177.78s |
| **`openclaw/openclaw`** (396k★) | `#213381` (`386791c6db`) → `#213645` (`ebc175803a`) | With Wise Memory | 2 (2) | **100.0% (2/2)** | **50.0% (1/2)** | **50.0% (1/2)** | 1/2 (50% all) | **0.0%** | **10.0 (-44.4%)** | **955,400 (-24.2%)** | **150.20s (-15.5%)** |
| **`pydantic/pydantic`** (30k★) | `#13890` (`8fb804027c`) → `#13951` (`c821eaccf9`) | Without Wise Memory | 2 (2) | 100.0% (2/2) | 100.0% (2/2) | 100.0% (2/2) | 0/2 | 0.0% | 10.5 | 281,301 | 47.79s |
| **`pydantic/pydantic`** (30k★) | `#13890` (`8fb804027c`) → `#13951` (`c821eaccf9`) | With Wise Memory | 2 (2) | 100.0% (2/2) | 100.0% (2/2) | 100.0% (2/2) | 0/2 | 0.0% | 10.5 (0.0%) | **255,700 (-9.1%)** | **47.61s (-0.4%)** |
| **`encode/httpx`** (16k★) | `#2523` (`4cbf13ece2`) → `#2539` (`bddd774ce0`) | Without Wise Memory | 2 (2) | 100.0% (2/2) | 100.0% (2/2) | 100.0% (2/2) | 0/2 | 0.0% | 3.5 | 139,039 | 24.82s |
| **`encode/httpx`** (16k★) | `#2523` (`4cbf13ece2`) → `#2539` (`bddd774ce0`) | With Wise Memory | 2 (2) | 100.0% (2/2) | 100.0% (2/2) | 100.0% (2/2) | 0/2 | 0.0% | 4.0 (+14.3%) | **135,924 (-2.2%)** | 25.42s (+2.4%) |
| **`fastapi/fastapi`** (105k★) | `#13314` (`15dd2b67d3`) → `#13442` (`74fe89bf35`) | Without Wise Memory | 2 (2) | 100.0% (2/2) | 100.0% (2/2) | 100.0% (2/2) | 0/2 | 0.0% | 5.0 | 199,513 | 28.85s |
| **`fastapi/fastapi`** (105k★) | `#13314` (`15dd2b67d3`) → `#13442` (`74fe89bf35`) | With Wise Memory | 2 (2) | 100.0% (2/2) | 100.0% (2/2) | 100.0% (2/2) | 0/2 | 0.0% | 6.0 (+20.0%) | 208,503 (+4.5%) | 38.11s (+32.1%) |
| **Overall (All 4 Repos)** | — | Without Wise Memory | 8 (7) | 87.5% (7/8) | 75.0% (6/8) | 85.7% (6/7) | 1/7 (12.5% all) | 12.5% (1/8) | 8.00 | 357,073 | 54.39s |
| **Overall (All 4 Repos)** | — | With Wise Memory | 8 (8) | **100.0% (8/8)** | **87.5% (7/8)** | **87.5% (7/8)** | 1/8 (12.5% all) | **0.0% (0/8)** | **7.62 (-4.7%)** | 388,882 (+8.9%)* | 65.34s (+20.1%)* |

*(\*Overall token and wall-time means include only completed trials; because `without_wisemem` timed out at `300s` on 1 of the 2 expensive ~1M-token OpenClaw trials, its aggregate mean averages only 1 OpenClaw run vs. 2 for `with_wisemem`. Within OpenClaw itself, Wise Memory cut completed-run tokens by **-24.2%** and shell calls by **-44.4%**.)*

**Honest takeaway from Part 1:**
1. On **`openclaw/openclaw#213381`** (a brand-new Dec 2026 cross-subsystem conflict between `src/plugins/` and `src/templates/bundled-plugin.preflight.test.ts`), the unbriefed baseline had **0/2 all-trial pass** (1 `300s` timeout + 1 evaluated `bundled-plugin.preflight.test.ts` failure, i.e. `0/1` evaluated). Pre-edit briefing raised target pass `1/2 → 2/2` (`50% → 100%`), raised selected target+regression pass to **`1/2` (`50%`)**, and cut completed-run shell calls **-44.4%** and total tokens **-24.2%** — while the remaining 1/2 regression proves soft prompt briefings still need **deterministic CI gating (`wisemem check --fail-on-regression`)** to block regressions before merge.
2. On well-known historical public Python OSS issues (`pydantic#13890`, `httpx#2523`, `fastapi#13314`), `gpt-6.1-terra` (`effort=medium`) already passed 100% without Wise Memory; briefings reduced tokens on Pydantic (**-9.1%**) and HTTPX (**-2.2%**) and added modest overhead on FastAPI (**+4.5%**).

---

## Part 2 — Controlled Live Coding-Agent Benchmark (70 Isolated Trials)

- Per-trial summary records: [`benchmarks/results/2026-12-10-live-70-trials.json`](../benchmarks/results/2026-12-10-live-70-trials.json)
- Runner script: [`benchmarks/run_live_bench.py`](../benchmarks/run_live_bench.py)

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

## Part 3 — Day-1 `wisemem scan` Snapshot (10 Real Repos)

Saved scan snapshot: [`benchmarks/results/2026-12-10-wisemem-scan-10-repos.json`](../benchmarks/results/2026-12-10-wisemem-scan-10-repos.json)

Running read-only `wisemem scan --max-commits 2000` (zero files written, <2 seconds per repo) across **4 major public OSS repos** plus **Skysay** and **5 Unigox production repos** (every cell below matches the saved JSON verbatim):

| Repository | Type | Commits Scanned | Revert Commits | Fix Commits | Model / Prompt Commits | Repeat-Fix / Revert Hotspots | Auto-Detected Runners | #1 Hotspot Flagged |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| **`openclaw/openclaw`** (396k★) | Public OSS | 2,000 | 8 | 1,520 | 125 | 6,376 | `vitest` | `apps/.i18n/native-source.json` |
| **`fastapi/fastapi`** (105k★) | Public OSS | 2,000 | 1 | 110 | 53 | 92 | `pytest` | `scripts/lint.sh` |
| **`pydantic/pydantic`** (30k★) | Public OSS | 2,000 | 20 | 416 | 5 | 440 | `pytest` | **`pydantic/type_adapter.py`** *(exact file of `#13890`)* |
| **`encode/httpx`** (16k★) | Public OSS | 1,488 | 4 | 135 | 0 | 63 | `pytest` | **`httpx/_utils.py`** *(exact file of `#2523`)* |
| **Skysay** | Production AI voice | 2,000 | 24 | 377 | 157 | 836 | `pytest` | `docs/AUTO_DEPLOY.md` |
| **Unigox `unigox.com`** | Production fintech | 2,000 | 2 | 867 | 3 | 825 | `node-test` | `scripts/compliance-transfer-links.test.mjs` |
| **Unigox `trades`** | Production fintech | 1,070 | 9 | 421 | 8 | 341 | `go-test` | `internal/service/partner_offramp.go` |
| **Unigox `agent-scripts`** | Production fintech | 1,067 | 12 | 396 | 30 | 278 | `vitest` | `vendor-agent-lightnet/scripts/vendor-agent.ts` |
| **Unigox `account`** | Production fintech | 1,841 | 12 | 442 | 0 | 285 | `go-test` | `internal/handler/handler.go` |
| **Unigox `verification-service`** | Production fintech | 985 | 6 | 310 | 14 | 151 | `jest` | `README.md` |

Notice how `wisemem scan` auto-detected `go-test` (`trades`, `account`) and `node-test` (`unigox.com`) on Unigox's production repos alongside `pytest`, `vitest`, and `jest` — directly motivating the built-in `wisemem-convert go-test` and `wisemem-convert node-test` converters in v0.6.0. *(Skysay and Unigox repositories are private production codebases, so only the aggregate `wisemem scan` summary above is committed in this public repo.)*

---

## Reproduce It Yourself

```bash
# 1. Day-1 read-only scan on any repository
wisemem scan --repo . --max-commits 2000

# 2. Controlled 70-trial Python fixture benchmark
python3 benchmarks/run_live_bench.py \
  --model gpt-6.1-terra --effort low --trials 2 --workers 5 \
  --out benchmarks/results/my-70-trial-run.json

# 3. Real public OSS reverted-PR benchmark (after cloning repos & venvs into <cache-dir>)
python3 benchmarks/run_real_oss_bench.py \
  --cache-dir <cache-dir> --model gpt-6.1-terra --effort medium --trials 2 \
  --out benchmarks/results/my-real-oss-run.json
```

## Methodology & Honest Limitations

- **Simulated prompt injection, not a live hook run:** `with_wisemem` / `with_wisemem_hook` injects the output of `wisemem_agent.hooks.pre_edit(...)` into the initial prompt rather than triggering a live Claude Code `PreToolUse` hook; real hook runtime/latency is not measured here.
- **Curated prior failure notes:** The `sim-log` entries in both live benchmarks include author-written `dropped_note` summaries describing the held-out regression (representing disciplined author notes in `wisemem measure --dropped --note ...`, derived directly from the real GitHub revert PRs/issues in Part 1). Lower-quality or omitted notes will provide less signal.
- **Per-trial summary JSON, not raw event transcripts or Vitest payloads:** The saved JSON files store per-trial aggregate metrics (tokens, command counts, pass/fail outcomes, errors) rather than full Codex JSONL transcripts. In particular, `2026-12-10-real-oss-16-trials.json` was recorded using Vitest `--reporter=json` (`numTotalTests`, `numPassedTests`, `numFailedTests`, `success`, exit code `0`/`1`) without embedding the raw Vitest JSON files; `benchmarks/run_real_oss_bench.py` has since been hardened with stricter suite/test consistency checks (tested in `tests/test_v060.py`), runs OpenClaw trials inside isolated temporary copies so cached checkouts are never mutated, and persists compact `vitest_reports` summary counts on future runs.
- **Small `n` and single model:** Tested on `gpt-6.1-terra` on `2026-12-10` (`n = 70` fixture trials at `effort=low`, `n = 16` real-OSS trials at `effort=medium`). Results on other models, higher reasoning budgets, or larger trial counts will vary.
- **Assumes prior attempts were logged:** Wise Memory surfaces only attempts recorded and shared in `--store`. An unrecorded local `git reset` cannot be surfaced (though Day-1 `wisemem scan` surfaces historical git `Revert` commits as read-only heuristics).
