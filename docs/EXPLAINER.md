# Wise Memory — Self-Improvement Memory (`wisemem`) — Explainer & Architecture Recommendations

## Why Memory Alone Is Not Enough

Most agent stacks today invest in two layers:

1. **Agent memory (`Mem0`, `Honcho`, `Zep` / `Graphiti`, `Letta`, `Hindsight`, `LangMem`, `Supermemory`, `Cognee`, `claude-mem`, `OpenMemory`, `MEMORY.md`)** remembers **what happened** — past conversations, user facts, peer models, temporal graphs, and session notes.
2. **Evals and test suites (`pytest`, `Jest`, `Vitest`, `Promptfoo`, `DeepEval`, `Agnost AI`, `Braintrust`, `Langfuse`, `LangSmith`)** tell you **whether things pass right now**.

Neither layer reliably answers the question engineers and coding agents hit every week:

> **For the file or failing case I am about to touch, what was already tried, what was it predicted to fix, what actually fixed or regressed, and why did the author keep or drop it?**

When that record is missing, three failure modes repeat across teams and coding-agent sessions:

### 1. Voice-agent hang-up & hidden regression

> **Agent:** Can you give me your account number?  
> **Caller:** One second, let me find it…  
> *(four seconds of silence)*  
> **Agent:** Thank you for calling, goodbye.

* **Without Wise Memory:** Someone edits the silence prompt, re-runs the recorded calls, sees the pass count stay `41/42`, and merges *"Fixed the hang-up."* Nobody notices that the hang-up case still failed while a silent-abandonment case regressed and now leaves dead calls open.
* **With Wise Memory:** Before running the replay pack, the author writes down the predicted case (`wisemem predict`). `wisemem measure` or `wisemem check` compares baseline vs. candidate by exact case name and reports `0 of 1 predicted fixed · 1 regressed`. If the change is kept anyway, the log explicitly prints `KEPT by the author, although nothing predicted was fixed and 1 regressed`.

### 2. Coding-agent "Groundhog Day" retry

> **Engineer (Week 1):** The retry client gives up on timeouts in `src/client/retry.py`. Fix it.  
> **Agent (Week 1):** *(Edits `src/client/retry.py`; fixes `test_timeout_is_retried`, breaks `test_503_is_retried`, records the attempt with `--dropped --note "fixed timeout but broke 503"`, and reverts the code change.)*  
> **Engineer (Week 3):** Timeouts in `src/client/retry.py` still fail. Take a look.  
> **Agent (Week 3):** *(Without Wise Memory, git history only contains merged winners. The agent independently reinvents the exact same timeout edit and burns another cycle discovering `test_503_is_retried`.)*

* **With Wise Memory:** Before editing `src/client/retry.py`, the agent runs `wisemem why --file src/client/retry.py` and immediately sees the dropped attempt and the `test_503_is_retried` regression — without searching a raw chat-memory store.
* **Honest boundary:** `why` searches only the attempts recorded and shared in the store directory (`./sim-log` or `--store`). A local `git reset` that was never recorded in the store is not visible to anyone else.

### 3. Model-upgrade guard review

> **Engineer:** We're upgrading our support agent from `model-a` to `model-b`. Which of our old prompt guards are still needed, and which were only workarounds for `model-a`?

* **Without Wise Memory:** Prompts accumulate guards indefinitely because nobody knows which case a rule protected or which model it was measured against.
* **With Wise Memory:** `wisemem-agent record` stamps `(harness, model, effort)` from `--model` / `WISEMEM_MODEL`, hook stdin payloads, harness/provider env vars, or the harness's configured default model across 15+ coding agents (Claude Code, Codex, Gemini CLI, Antigravity, OpenClaw, Hermes, Pi, OpenCode, Goose, Kimi Code, Grok CLI, Cursor, Windsurf, Continue, Aider, or generic model env vars; pass `--model` / `WISEMEM_MODEL` if an ephemeral in-session `/model` override is not reflected in env/config). When you switch models, `wisemem-agent session-start` and `wisemem-agent upgrade-plan` automatically detect kept workarounds verified only under older models (or use core `wisemem audit --reference <model-b-attempt-id>` to compare against an explicit measured reference attempt).

---

## Works Alongside Mem0, Honcho, Zep, Letta, Hindsight, LangMem, Supermemory, Cognee, claude-mem, OpenMemory & Any Other Memory Solution

Wise Memory is deliberately built to **coexist side by side** with every memory system rather than replace or wrap it:

- **Mem0 + Wise Memory:** Mem0 recalls user preferences, domain facts, and conversation summaries at runtime. Wise Memory lives in `./sim-log` and records which prompt, retrieval, or code changes were tested against named eval cases and why they were kept or dropped. Neither system modifies the other's storage.
- **Honcho + Wise Memory:** Honcho builds peer/user representations and dialectical context across sessions. Wise Memory records engineering experiments over the agent's prompts, tools, and harness so teams do not repeat failed edits or lose track of which prompt guards protect which regression cases.
- **Zep / Graphiti, Letta (MemGPT), Hindsight, LangMem, Supermemory, Cognee, `claude-mem`, OpenMemory, `MEMORY.md`, `AGENTS.md`, or any custom store:** When kept in its own `--store` directory (default `./sim-log`), core `wisemem` writes only inside `--store` (and `wisemem scan` is strictly read-only on `--repo`). Your memory database, knowledge graph, vector store, and markdown instruction files stay untouched.

| Layer | Examples | Question answered | Role in the stack |
| --- | --- | --- | --- |
| **Memory** | `Mem0`, `Honcho`, `Zep` / `Graphiti`, `Letta`, `Hindsight`, `LangMem`, `Supermemory`, `Cognee`, `claude-mem`, `OpenMemory`, `MEMORY.md`, any memory DB | *"What happened?"* | Stores user facts, peer models, temporal graphs, preferences, and session notes. |
| **Evals & Tests** | `pytest`, `Jest`, `Vitest`, `Promptfoo`, `DeepEval`, `Agnost AI`, `Braintrust`, `Langfuse`, `LangSmith` | *"Did it pass right now?"* | Runs suites and produces per-case pass/fail/skip reports. |
| **Wise Memory** | `wisemem` | *"What was tried, what fixed or regressed vs. what was predicted, and why was it kept or dropped?"* | Sits beside both in one directory; replaces neither. |

See [`docs/INTEGRATIONS.md`](INTEGRATIONS.md) for side-by-side coexistence across all 10+ memory ecosystems, coding agents, and eval-converter recipes.

---

## Architecture Recommendations & Design Rationale

Every v0.3.0 design choice is deliberate:

1. **Keep the core zero-dependency, deterministic, and strictly bounded to `--store`.**
   * Developers distrust tools that mutate `CLAUDE.md`, `MEMORY.md`, `~/.claude/settings.json`, or install background hooks automatically. Keeping core `wisemem` stdlib-only, rejecting symlinks in the store, and verifying every CLI subcommand in `NothingOutsideTheStoreTest` preserves that trust boundary.
2. **One clean package & CLI name (`wisemem`) while preserving store file compatibility.**
   * `pyproject.toml` ships as `wisemem` (`Wise Memory — Self-Improvement Memory`) with one primary CLI `wisemem` plus opt-in companions (`wisemem-agent`, `wisemem-mcp`, `wisemem-convert`, `wisemem-server`). Existing `sim.attempt.v1` attempt files, `sim.eval_result.v2` inputs, and default `./sim-log` store paths remain readable without migration.
3. **Keep `measured` separate from `decided` — and never inflate claims.**
   * `kept` and `dropped` are author statements, not proof of causation. `why` groups by `Kept by author` and `Dropped by author`, and `check` labels overlapping entries `Related attempts` with explicit chronology (`earlier` / `later`) rather than asserting a file overlap is a proven dead end.
4. **Enforce strict evidence states (`recorded`, `live`, `unmeasured`) in `check`.**
   * Policy gates that inspect measurement outcomes (`--fail-on-regression`, `--fail-on-missed`, `--fail-on-late-prediction`) refuse to silently pass when no measurement exists (exit `2`). `--fail-on-kept-without-fix` requires a recorded decision (`evidence_state == "recorded"`). `--fail-on-unmeasured` fails (exit `1`) when neither a recorded nor a live comparison exists.
5. **Require an explicit `--reference <attempt-id>` for setting-drift audits.**
   * Guessing the "newest model" from `measured.at` breaks whenever an older-model run is logged late or two benchmarks share an evaluator. Requiring an explicit measured reference attempt and comparing `evaluator`, `benchmark`, `instrument`, and `labels` as separate namespaces eliminates silent false positives.
6. **Isolate the GitHub Action (`action.yml`) and keep it read-only.**
   * `action.yml` runs `python3 -I -B "$GITHUB_ACTION_PATH/scripts/run_action.py"` so PR-controlled files in the checkout directory or `PYTHONPATH` cannot shadow `wisemem`. All inputs pass through environment variables (zero shell interpolation), Markdown output escapes untrusted text and bounds size, and the Action writes only to `$GITHUB_STEP_SUMMARY` under read-only `pull_request` permissions (no `pull_request_target`, no write-token comment mutation).
7. **Keep companion automation strictly opt-in and isolated from core `wisemem`.**
   * Higher-automation workflows — coding-agent `PreToolUse` hooks (`wisemem-agent`), confined stdio MCP (`wisemem-mcp`), strict eval/runner converters (`wisemem-convert`), model-upgrade re-verification checklists (`wisemem-agent upgrade-plan`), and the self-hosted team sync server + read-only Web UI (`wisemem-server` + `Dockerfile`) — live in separate packages (`wisemem_agent`, `wisemem_cloud`) with explicit authority boundaries, while core `wisemem` remains tiny, auditable, zero-dependency, and strictly verified by `NothingOutsideTheStoreTest`.
