# Self-Improvement Memory (SIM)

**A zero-dependency implementation of Self-Improvement Memory for Continual Recursive Self-Improvement ([arXiv:2611.18856v1](https://arxiv.org/abs/2611.18856)), built for real multi-agent harnesses, replay packs, and cross-model / cross-dataset adaptation.**

Works across **Claude Code**, **Codex CLI**, **Antigravity**, **Hermes Agent**, and **OpenClaw** via one Python stdlib core, CLI (`sim-mem`), stdio MCP server (`sim-mem-mcp`), Agent Skill (`SKILL.md`), Claude Code hooks, and a native Hermes standalone plugin.

---

## Why SIM instead of `MEMORY.md` / episodic memory dumps?

Most agent memory systems (`MEMORY.md`, `claude-mem`, RAG transcripts, in-place skill patching) serve the **task-solving worker** with flat prose lessons or episodic dumps. When you switch models or move to a new task distribution, raw prompts/code and prose rules fail to tell the harness optimizer *why* an edit existed, *what* it was predicted to fix, *what actually happened*, and *which model or benchmark* produced it.

In [arXiv:2611.18856v1](https://arxiv.org/abs/2611.18856), **Problem-Only Memory** (storing root causes/traps alone) was inconsistent — sometimes performing *worse* than no memory at all — whereas **Full SIM** (problem-grouped edits + rationales + pre-committed predictions + objective measured outcomes + provenance) outperformed harness-only and root-cause-only transfer across all 4 tested domains.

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
