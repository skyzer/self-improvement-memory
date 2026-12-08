# Self-Improvement Memory (SIM) — Evaluation Report

This report records reproducible evaluations of `self-improvement-memory` across two tiers:

1. **Tier 1 (`evals/mechanism_suite.py`):** Deterministic mechanism, contract, replay-parity, privacy, concurrency, and legacy migration isolation suite (zero API cost).
2. **Tier 2 (`evals/live_crsi_eval.py`):** Live-LLM paired Continual Recursive Self-Improvement (CRSI) evaluation across 5 matched-budget arms on preregistered disjoint evolve/held-out executable harness suites (`evals/crsi_tasks.py`), running candidate harnesses inside an OS sandbox (`macos_seatbelt`) with complete auditable candidate, proposal, baseline, and SIM-store artifacts saved under `evals/live_crsi_artifacts/run_20261208T214247Z_57186/`.

All numbers below are copied verbatim from the checked-in run. Where our measurements are directionally positive without reaching `p < 0.05` at `n = 6`, we state that plainly and separate our measurements from claims reported in [arXiv:2611.18856v1](https://arxiv.org/abs/2611.18856).

---

## Tier 1: Deterministic Mechanism, Contract & Isolation Suite

Command: `python3 evals/mechanism_suite.py` (elapsed: `0.361s`, **6/6 checks passed**).

| Check | Result | Measured Evidence |
|---|---|---|
| `precommitment_integrity_and_idempotency` | PASS | Tampered `predicted[]` blocked (`ConflictError`); wrong `candidate_ref` blocked (`ConflictError`); duplicate artifact ingestion idempotent (`True`) |
| `skysay_replay_regression_and_crash_parity` | PASS | Exact parity with `apps/voice/replay_judges.py:compare_to_baseline` across `pass->fail`, `fail->skip`, `skip->fail`, dropped case (`4` regressions, `1` improvement); harness crash flagged `valid=False` and quarantined |
| `workflow_decision_replay_identity_and_partial_expected` | PASS | Same `(set, case, step_id)` with distinct `index` and `kind` scored without collision (`1` pass, `1` fail, `2` total); partial `expected` dicts matched field-wise |
| `privacy_projection_fuzz_vectors` | PASS | `20/20` forbidden patterns blocked (POSIX/Windows paths, emails, phone numbers, call IDs, API keys, oversized/empty strings) |
| `multiprocess_flock_120_concurrent_transactions` | PASS | 8 concurrent OS processes × 15 transactions = `120/120` proposals persisted with 0 lost updates and 0 JSON corruption |
| `legacy_migration_zero_verified_pollution` | PASS | Deterministic 5-file synthetic legacy migration (`2` directives, `1` quarantined legacy note, `2` archived snapshots, **`0` unverified entries in `ledger.json`**). On a real production workstation cutover (`865` legacy Claude `MEMORY.md` files, `~3.07 MB`), non-destructive migration yielded `60` active directives, `793` quarantined legacy notes, `12` archived snapshots, and `0` verified ledger pollution, replacing a `3.10 GiB` (`3,325,968,384`-byte) `claude-mem.db` |

Unit test suite: `python3 -m unittest discover -s tests -v` — **14/14 passed** on both macOS Apple Silicon workstations (Python 3.14.8 and Python 3.14.9), including OS Seatbelt sandbox checks, Linux `bwrap` argv validation, crash-recovery reconciliation by `attempt_uuid`, carry idempotency, zero-TOCTOU single-read artifact hashing, tuple-disjoint privacy-safe JUnit encoding, lossless workflow threshold binding, and JSON-RPC 2.0 MCP server hardening.

---

## Tier 2: Live LLM Paired CRSI Evaluation (`evals/live_crsi_results.json`)

Command:
```bash
python3 evals/live_crsi_eval.py \
  --pairs 6 --rounds 3 --candidates 2 \
  --model grok-4.20-0309-non-reasoning \
  --out evals/live_crsi_results.json \
  --artifacts-dir evals/live_crsi_artifacts
```

### Protocol & Auditability
- **Suite digest (`suite_sha256`):** `b7346d419e2631b1babd4c4ba7713ce99a33a5a128ce41aa7fc3acc59edfcde1`
- **Disjoint splits:** Source (`10` evolve / `10` held-out) -> Target (`14` evolve / `14` held-out). Held-out inputs, labels, and scores are never shown to proposer, selector, or SIM. Quote-repair verifiers assert full command content preservation, and mixed-transport verifiers assert exact control-token sequence (`["ENTER"]`) and segment reconstruction (`["m" * 130, ""]`) alongside chunk bounds.
- **OS-sandboxed isolation (`sandbox_mode = macos_seatbelt`):** Every candidate `harness.py` executes inside a deny-default `/usr/bin/sandbox-exec` Seatbelt profile blocking network sockets, process fork/exec, all filesystem writes, and all host filesystem reads outside the Python runtime and candidate temp dir, layered with `python3 -I`, sanitized env, `RLIMIT_CPU=2` / `RLIMIT_FSIZE=0`, and AST rejection of forbidden imports, wildcard/private `ImportFrom` symbols, private/dunder attributes/names, and dynamic reflection builtins.
- **Pre-commitment & rejected-attempt retention:** On all SIM-backed stages (`source`, `full_sim`, `problem_only`), every candidate's original predictions are sealed via `SIMStore.propose()` *before* executing the sandboxed evaluator, and every evaluated candidate (accepted, rejected, or invalid/quarantined) is ingested against baseline artifact digests. Control arms (`cold_start`, `harness_transfer`, `narrative_memory`) carry no SIM store by experimental design, while still saving every candidate's pre-evaluation proposal record, source code, candidate eval JSON, and round baseline eval JSON for full auditability. `full_sim` renders `render(mode="full")` so the proposer sees verified accepted fixes *and* verified rejected dead ends.
- **Auditable run artifacts (`evals/live_crsi_artifacts/run_20261208T214247Z_57186/`):** Preserves all `216` candidate `.py` files, all `216` pre-evaluation proposal JSON files, all `324` candidate and baseline evaluator JSON artifacts (matching all `178` ledger/quarantine `artifact_sha256` digests and all `178` `baseline_artifact_sha256` digests — `174` ledger + `4` quarantine — byte-for-byte), all `36` source/final harnesses, and all `18` SIM stores (`ledger.json`, `proposals.json`, `quarantine.json`).
- **Total API usage:** `216` LLM calls, `557,848` prompt tokens (`80,512` cached), `305,172` completion tokens, **$1.38 USD total cost**.

### Source-Stage Summary (`n = 6` Independent Source Runs)

| Pair | Source Evolve (passed/10) | Source Held-Out (passed/10) | Start Target Held-Out (passed/14) | Source Accepted / Rejected / Quarantined | Source SIM Problem Groups |
|---:|---:|---:|---:|---:|---:|
| 1 | 7/10 (70%) | 3/10 (30%) | 2/14 (14.29%) | 1 / 5 / 0 | 1 |
| 2 | 7/10 (70%) | 5/10 (50%) | 4/14 (28.57%) | 3 / 3 / 0 | 6 |
| 3 | 9/10 (90%) | 6/10 (60%) | 4/14 (28.57%) | 2 / 4 / 0 | 5 |
| 4 | 9/10 (90%) | 5/10 (50%) | 3/14 (21.43%) | 2 / 4 / 0 | 5 |
| 5 | 7/10 (70%) | 7/10 (70%) | 3/14 (21.43%) | 1 / 5 / 0 | 3 |
| 6 | 8/10 (80%) | 5/10 (50%) | 4/14 (28.57%) | 1 / 4 / 1 | 1 |

### Target-Stage Results (Held-Out Scores, `n = 6` Paired Continuations)

Seed baseline held-out scores: Source = `2/10` (`20.0%`), Target = `3/14` (`21.43%`).

| Arm | Mean Held-Out Target (cases / %) | Mean Source Retention (cases / %) | Mean Prompt Tokens | Mean Cached Tokens | Per-Pair Target Passed (/14) |
|---|---:|---:|---:|---:|---|
| `cold_start` | 6.833 / 48.81% | 4.833 / 48.33% | 12,067 | 3,520 | `6, 7, 6, 7, 6, 9` |
| `harness_transfer` | 7.500 / 53.57% | 5.000 / 50.00% | 12,687 | 2,645 | `3, 6, 11, 9, 7, 9` |
| `problem_only` | 7.167 / 51.19% | **5.500 / 55.00%** | 12,556 | 1,792 | `7, 7, 8, 7, 7, 7` |
| `narrative_memory` (`MEMORY.md` style) | 6.167 / 44.05% | 4.333 / 43.33% | 13,524 | 1,899 | `5, 4, 8, 6, 7, 7` |
| `full_sim` (`render --mode full`) | **8.167 / 58.33%** | 5.167 / 51.67% | 29,250 | 1,472 | `8, 7, 8, 6, 11, 9` |

### Paired Comparisons (`full_sim` minus Control, Exact Integer Case-Count Wilcoxon)

All Wilcoxon signed-rank `p`-values are computed via exact sign enumeration on **unrounded integer pass-count differences** (`int_diffs`) before converting to display percentages.

| Comparison | Mean Delta (cases / pts) | W / T / L | Exact Integer Diffs | Two-Sided Exact Wilcoxon `p` |
|---|---:|---:|---|---:|
| `full_sim` vs `cold_start` | +1.333 / +9.52 | 3 / 2 / 1 | `[+2, 0, +2, -1, +5, 0]` | `0.2500` |
| `full_sim` vs `harness_transfer` | +0.667 / +4.76 | 3 / 1 / 2 | `[+5, +1, -3, -3, +4, 0]` | `0.6250` |
| `full_sim` vs `problem_only` | +1.000 / +7.14 | 3 / 2 / 1 | `[+1, 0, 0, -1, +4, +2]` | `0.3750` |
| `full_sim` vs `narrative_memory` | +2.000 / +14.29 | **4 / 2 / 0** | `[+3, +3, 0, 0, +4, +2]` | `0.1250` |

### Honest Interpretation (Separating Our Measurements from Paper Claims)

1. **What our Tier 2 benchmark actually measured:**
   - `full_sim` achieved the highest mean held-out target score across all 5 arms (**`58.33%`**, `8.167/14`) and won more pairs than it lost against every control arm — including **`4W / 2T / 0L`** (`+14.29 pts`, `p = 0.125`) over flat `narrative_memory` (`MEMORY.md` style, which scored **below** both `harness_transfer` and `cold_start` at `44.05%` and had the lowest source retention at `43.33%`).
   - **Not statistically significant at `p < 0.05` (`n = 6`, `p = 0.125` to `0.625`):** Six pairs provide directional evidence only; with 4 non-zero pairs, `0.125` is the smallest attainable two-sided exact Wilcoxon `p`-value (`2 / 2^4`).
   - **Source retention:** `problem_only` led slightly (`55.00%`), followed by `full_sim` (`51.67%`) and `harness_transfer` (`50.00%`), with `cold_start` (`48.33%`) and `narrative_memory` (`43.33%`) trailing.
   - **Measured token overhead:** Rendering all verified accepted + rejected attempts (`mode="full"`) increased mean prompt tokens to `29,250` (`2.31×` `harness_transfer`'s `12,687`). Using `--mode paper` or compacting superseded/rejected attempts trades lower prompt cost for less negative-attempt history.
2. **Untested scaling hypothesis vs. paper-reported evidence:**
   - In [arXiv:2611.18856v1](https://arxiv.org/abs/2611.18856), Yu et al. report larger, statistically stronger SIM gains on multi-round, full-repository benchmarks (e.g., Terminal-Bench, SWE-bench, OSWorld, and workspace automation with ~1,700-line harnesses evolved over 10+ rounds).
   - Our Tier 2 benchmark did **not** vary harness size or round count; whether this implementation's SIM advantage scales up (and whether its token overhead amortizes favorably) on larger multi-file production harnesses remains an **untested hypothesis** to validate directly on live production replay packs.
