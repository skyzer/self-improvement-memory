# Self-Improvement Memory (SIM)

**A zero-dependency implementation of Self-Improvement Memory for Continual Recursive Self-Improvement ([arXiv:2611.18856v1](https://arxiv.org/abs/2611.18856)), built for real multi-agent harnesses, replay packs, and cross-model / cross-dataset adaptation.**

Works across **Claude Code**, **Codex CLI**, **Antigravity**, **Hermes Agent**, and **OpenClaw** via one Python stdlib core, CLI (`sim-mem`), stdio MCP server (`sim-mem-mcp`), Agent Skill (`SKILL.md`), Claude Code hooks, and a native Hermes standalone plugin.

---

## Why SIM instead of `claude-mem`, `Mem0`, `Zep`, `MEMORY.md`, or self-editing skills?

Most agent memory systems (`claude-mem`, `Mem0`, `Zep / Graphiti`, `MEMORY.md`, RAG transcripts, in-place skill patching) are built for **conversational or episodic recall** — remembering *what* happened or *what* to do. They are **not** built for **continual harness & skill evolution across model swaps**.

When you upgrade from one LLM or agent to a newer one, flat memory files and episodic logs either bloat into gigabytes of stale context or tell the new model obsolete workarounds without explaining *why* a guard existed, *what* it was predicted to fix, *whether it actually worked*, or *which model quirk* required it.

### Architectural Comparison

| Capability | **SIM (`self-improvement-memory`)** | **`claude-mem`** | **`Mem0`** | **`Zep` (`Graphiti`)** | **Flat `MEMORY.md` / `CLAUDE.md`** | **Self-Editing Skills (`SKILL.md` / Curator)** | **Code-Only Transfer (No Memory)** |
|---|---|---|---|---|---|---|---|
| **Primary job** | Verified harness, prompt & skill evolution across model/task shifts | Local coding-session continuity & recall | General user/agent fact personalization | Bi-temporal entity & relationship graphs | Manual project notes & rules | Procedural "how-to" instructions | Carry evolved code/prompts only |
| **Stores *why* + causal rationale** | **Yes** (problem-grouped rationale + diff + files) | Partial (compressed session summaries) | No (atomic facts) | Partial (entity timeline edges) | Unstructured prose | No (overwrites *what* to do) | No (only final code survives) |
| **Pre-committed predictions before eval** | **Yes** (`proposals.json`, SHA-256 sealed pre-eval) | No | No | No | No | No | No |
| **Objective verification gate** | **Yes** (only real evaluator outputs enter `ledger.json`; crashes/dirty/mismatched runs → `quarantine.json`) | No (LLM observer summaries) | No (LLM extraction) | No (LLM extraction) | No | Usually no (in-place patching) | External tests only |
| **Preserves failed / rejected dead ends** | **Yes** (`accepted: false` kept so future rounds stop repeating dead ends) | Mixed in chronological logs | Overwritten / dropped | Superseded edges | Usually omitted or stale | Lost when overwritten | Lost |
| **Survives model / agent upgrades** | **Yes** (`carry` preserves `domain \| benchmark \| model` provenance & flags `needs_target_verification`) | Weak (session logs lack model/eval binding) | Weak (facts lack model/harness provenance) | Tracks *when* true, not *which model/eval* proved it | Rots across model upgrades | Carries obsolete workarounds blindly | Often starts *worse* than bare seed |
| **Bloat control** | **Bounded** (`directives.json` cap + separated `quarantine.json` + compaction; replaced a `3.10 GiB` `claude-mem.db` + `865` MD files in cutover) | Grows continuously (multi-GB SQLite DB over heavy use) | Vector + SQL store | Growing graph DB | Unbounded file sprawl | Skill drift & conflicting patches | Zero memory overhead |
| **Runtime stack & privacy boundary** | **Zero dependencies** (Python 3.11+ stdlib, Git-safe JSON, fail-closed PII/secret rejection) | Bun/Node + SQLite + LLM observer worker (cloud sync optional) | Vector DB + SQL + LLM extraction (cloud/SDK) | Graph DB + LLM extraction (cloud/OSS) | Plain markdown (easy to leak paths/PII) | Plain markdown | Git repo |
| **Best used for** | Evolving harnesses, prompts, skills, guards, replay packs & surviving model swaps | Personal coding session recall | End-user chat memory & preferences | Enterprise temporal entity/CRM context | Tiny static repo instructions | Storing reusable *procedures* (pair with SIM for *why*) | Simple 1-file scripts |

> **Coexistence note:** SIM is not trying to replace end-user chat memory (`Mem0` / `Zep`) or conversational knowledge bases (`OpenViking`). Those remember *user facts*. SIM owns the **verified engineering/evolution memory** of your agent's harness, prompts, and skills — and replaces bloated `claude-mem` / `MEMORY.md` dumps with a clean separation between `ledger.json` (verified experiments) and `directives.json` (bounded operational rules).

---

### Benchmark Comparison (Measured vs. Paper Reference)

#### 1. Our Reproducible OS-Sandboxed Live Paired CRSI Benchmark (`docs/EVALUATION.md`)

`n = 6` independent paired source → target runs (`grok-4.20-0309-non-reasoning`, macOS `sandbox-exec` deny-default isolation, disjoint evolve/held-out suites, matched budgets, 216 LLM calls, `$1.38` USD total — every candidate `.py`, proposal, and evaluator JSON artifact checked into `evals/live_crsi_artifacts/`):

| Arm / Approach | Mean Held-Out Target | Mean Source Retention | Mean Prompt Tokens | `full_sim` vs. Arm (W / T / L, Δ pts, Exact Integer Wilcoxon `p`) |
|---|---:|---:|---:|---|
| **`full_sim` (SIM `render --mode full`, accepted + rejected)** | **58.33%** (`8.17/14`) | 51.67% | 29,250 | — |
| `harness_transfer` (evolved code only, no memory) | 53.57% (`7.50/14`) | 50.00% | 12,687 | 3W / 1T / 2L (`+4.76 pts`, `p = 0.6250`) |
| `problem_only` (root-cause problem names only) | 51.19% (`7.17/14`) | **55.00%** | 12,556 | 3W / 2T / 1L (`+7.14 pts`, `p = 0.3750`) |
| `cold_start` (bare seed harness, no memory) | 48.81% (`6.83/14`) | 48.33% | 12,067 | 3W / 2T / 1L (`+9.52 pts`, `p = 0.2500`) |
| `narrative_memory` (flat `MEMORY.md`-style notes) | 44.05% (`6.17/14`) | 43.33% | 13,524 | **4W / 2T / 0L** (**`+14.29 pts`**, `p = 0.1250`) |

**Honest takeaways from our run:**
- **`full_sim` ranked #1** on held-out target score (`58.33%`) and **never lost** to flat `MEMORY.md`-style `narrative_memory` (`4W / 2T / 0L`, `+14.29 pts`). Notably, flat unverified `narrative_memory` scored **worse than `cold_start`** (`44.05%` vs `48.81%`) and had the worst source retention (`43.33%`).
- **Caveats:** At `n = 6` pairs, none of the deltas cross `p < 0.05` (`p = 0.125` to `0.625` — directional signal, not confirmatory proof). Rendering full accepted + rejected history (`mode="full"`) also uses `~2.31×` prompt tokens vs. code-only transfer (`29,250` vs `12,687`). Use `--mode paper` or reserve SIM for real multi-round harnesses/replay packs rather than tiny one-off scripts.
- **Direct `claude-mem` / `Mem0` / `Zep` note:** We did not run live API benchmarks against `Mem0` or `Zep` cloud endpoints in Tier 2; the Tier 2 `narrative_memory` arm models flat prose/episodic notes, while the table above reflects verified architectural differences and a real workstation migration from a `3.10 GiB` `claude-mem.db` + `865` `MEMORY.md` files (`~3.07 MB`) down to `60` bounded directives + `0` unverified ledger pollution.

#### 2. Reference Paper Results ([arXiv:2611.18856v1](https://arxiv.org/abs/2611.18856) — Yu et al., Nov 2026)

In the original paper (separate from our Tier 2 run above, evaluated on full-repository multi-round benchmarks across Terminal-Bench, SWE-bench, OSWorld, and Workspace):
- Carrying over **harness code only** frequently started **below the bare seed harness** on a new model (up to **`-5.48 pts`** on Workspace).
- **Problem-Only Memory** was inconsistent and sometimes performed worse than no memory at all.
- **Full SIM** (problem-grouped edits + rationales + predictions + measured outcomes + provenance) outperformed harness-only and problem-only transfer across all 4 tested domains. See [docs/EVALUATION.md](docs/EVALUATION.md) for full details and audit instructions.

### Core architectural invariants

Every canonical workspace store (`.sim/`) strictly separates four JSON files under one stable cross-process lockfile (`.lock`, bounded `flock`, atomic `fsync` + `os.replace`):

1. **`ledger.json` (`sim.ledger.v1`) — Verified Evaluated SIM Records ONLY.**
   - Grouped by recurring root-cause problem (`P1`, `P2`, ...), with deterministic exact-name merging (`aliases`) that preserves full history.
   - Only objective evaluator artifacts can enter `ledger.json`. Failed/reverted/superseded edits stay recorded so future rounds do not repeat dead ends.
   - Multi-hop `carry` preserves original provenance and flags inherited remedies as `needs_target_verification` until proven on the target setting.
2. **`proposals.json` (`sim.proposals.v1`) — Immutable Pre-Commitment Envelopes.**
   - `sim-mem propose` hashes the entire hypothesis envelope (`problem`, `what`, `files`, `patch_sha256`, `baseline_ref`, `candidate_ref`, `benchmark_id`, `evaluator_id`, `predicted[]`) into `envelope_sha256` *before* evaluation.
   - `sim-mem ingest` refuses tampered envelopes, mismatched candidates/benchmarks, or conflicting re-ingestion (while making identical re-ingestion idempotent).
3. **`quarantine.json` (`sim.quarantine.v1`) — Unverified / Non-Comparable / Legacy Items.**
   - Legacy imports (`MEMORY.md`, Hermes `.curator_ledger.jsonl`), crashed/all-skip evaluations, dirty checkouts without content digests, and mismatched instruments route here — **excluded** from `paper` and `full` SIM views.
4. **`directives.json` (`sim.directives.v1`) — Compact Bounded Operational Directives.**
   - Replaces bloated `MEMORY.md` / episodic DBs for standing facts, preferences, constraints, and decoys without polluting the verified SIM experiment ledger.

### Public Privacy Projection

Public/git-tracked ledgers (`public_safe=True`, default) allow only opaque case IDs, enumerated judge/test statuses, SHA-256 digests, git revisions, numeric counts, relative repo paths, and sanitized prose. Absolute paths, emails, phone numbers, call IDs, secrets, and raw JUnit tracebacks are rejected before write.

---

## Quickstart

Requires **Python 3.11+** (zero third-party runtime dependencies).

```bash
pip install -e .
# or run directly: PYTHONPATH=src python3 -m sim_memory.cli --help
```

### 1. Initialize & read verified SIM context

```bash
sim-mem --workspace /path/to/repo init --domain coding --benchmark suite_v1 --model claude-opus
sim-mem --workspace /path/to/repo render --mode paper
```

### 2. Pre-commit a hypothesis BEFORE running tests or replays

```bash
sim-mem --workspace /path/to/repo propose \
  --new-problem "premature completion without execution verification" \
  --what "Block completion when previous turn had parse error or zero commands; cap at 3 rejections" \
  --file apps/voice/gate.py \
  --predict tests.test_gate::test_end_call_guard \
  --predict tests.test_gate::test_silence_rule \
  --benchmark voice-pack \
  --evaluator pytest.junit \
  --candidate <git-sha>
```

### 3. Ingest an objective evaluator artifact

Supports `replay-pack` (`skysay.replay_pack_results.v1`), `workflow-replay` (`workflow_decision_replay.py`), `pytest-junit`, and `eval-json` (`sim.eval_result.v1`). Use the same `--evaluator` and `--benchmark` committed in step 2:

```bash
sim-mem --workspace /path/to/repo ingest \
  --proposal PROP-1 \
  --format pytest-junit \
  --artifact junit.xml \
  --benchmark voice-pack \
  --evaluator pytest.junit \
  --candidate <git-sha> \
  --accepted
```

### 4. Carry verified experience across a model or benchmark shift

```bash
sim-mem --store ./source/.sim carry \
  --dest ./target/.sim \
  --into-domain coding \
  --into-benchmark suite_v2 \
  --into-model gemini-3.8-flash
```

---

## Agent & Harness Integrations

| Platform | Adapter | What it does |
|---|---|---|
| **Claude Code / Codex / Antigravity** | `sim-mem-mcp` (stdio MCP) + `adapters/skill/SKILL.md` | Native `sim_read_context`, `sim_propose`, `sim_ingest_eval`, `sim_carry`, `sim_audit`, `sim_directive_*` tools with explicit canonical workspace routing |
| **Claude Code Hooks** | `adapters/claude_hooks/session_start.py`, `stop_audit.py` | Frozen bounded session snapshot of active directives & SIM status + non-blocking stop notice for pending proposals |
| **Hermes Agent** | `adapters/hermes_plugin/` (`plugin.yaml` + `__init__.py`) | Standalone plugin coexisting with OpenViking; observes `on_skill_lifecycle` with model/provider provenance and registers `sim_*` tools |
| **OpenClaw** | `adapters/openclaw/SKILL.md` | Drop-in OpenClaw skill backed by `sim-mem` CLI |
| **Legacy Migration** | `sim-mem migrate --kind claude-memory\|hermes-curator` | Non-destructive SHA-256 manifest migration separating standing directives from quarantined legacy notes (zero pollution of verified `ledger.json`) |

---

## Reproducible Evaluations

### Tier 1 — Deterministic Mechanism, Contract, Privacy & Concurrency Suite (zero API cost)

```bash
python3 -m unittest discover -s tests -v
python3 evals/mechanism_suite.py
```

Verifies pre-commitment tamper detection, exact replay-pack regression parity (`pass->fail`, `pass->skip`, `fail->skip`, `skip->fail`, dropped case, crash/all-skip/instrument-mismatch quarantine), workflow `(set, case, index)` collision resistance, 20 privacy fuzz vectors, 120 concurrent multi-process `flock` transactions, and legacy memory footprint reduction.

### Tier 2 — Live LLM Paired CRSI Benchmark

```bash
XAI_API_KEY=... python3 evals/live_crsi_eval.py --pairs 6 --rounds 3 --candidates 2
```

Runs independent source-RSI runs on preregistered disjoint evolve/held-out executable harness suites inside an OS-sandboxed subprocess (`sandbox-exec` deny-default Seatbelt profile blocking network and host filesystem access on macOS, plus `python3 -I`, sanitized env, and AST/dunder guard), genuinely pre-committing each candidate's predictions before evaluation and ingesting both accepted and rejected candidates into SIM. Forks each identical source-evolved harness into matched-budget target arms (`cold_start`, `harness_transfer`, `problem_only`, `narrative_memory`, `full_sim`) using ONE shared LLM proposer and deterministic selector, saving auditable run artifacts and computing exact integer-count Wilcoxon signed-rank statistics.
