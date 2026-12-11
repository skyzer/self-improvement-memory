# Integrations & Coexistence — Wise Memory (`wisemem`)

## Works Side by Side with Mem0, Honcho, Zep, Letta, Hindsight, LangMem, Supermemory, Cognee, claude-mem, OpenMemory & Any Other Memory Solution

Wise Memory is an **experiment log** for test-measured changes, not a conversational, graph, or user-fact memory layer. When given its own `--store` directory (default `./sim-log`; do not point `--store` at another tool's data directory), it writes only inside `--store`, does not open or modify your memory provider's storage, and does not replace any memory system you already run.

| Memory solution | Primary job | How it coexists with Wise Memory (`./sim-log`) |
| --- | --- | --- |
| **Mem0** | Extracts and recalls user, session, and agent facts & preferences | Keep Mem0 for runtime user/session memory; use Wise Memory to record prompt/code changes, predictions, case-level diffs, and kept/dropped decisions. Neither modifies the other's store. |
| **Honcho** | User/peer modeling, session history, and dialectical user-state reasoning | Keep Honcho for peer representations and runtime user context; use Wise Memory to track engineering/prompt experiments measured against replay suites. |
| **Zep / Graphiti** | Bi-temporal knowledge graphs tracking changing entity facts over time | Keep Zep/Graphiti for temporal domain & user facts; use Wise Memory for test-backed change history (`why` a prompt guard or retrieval edit was kept or dropped). |
| **Letta (formerly MemGPT)** | Agent-managed core memory blocks and archival memory | Keep Letta for autonomous long-horizon agent state; use Wise Memory to verify edits to agent prompts, tools, or memory policies against regression cases. |
| **Hindsight** | Structured memory banks, recall/reflect loops, and mental models | Keep Hindsight for durable organizational/agent recall and mental models; use Wise Memory strictly as the immutable test-measured experiment ledger alongside it. |
| **LangMem** | Semantic, episodic, and procedural memory inside LangGraph / LangChain | Keep LangMem inside LangGraph nodes; use Wise Memory in git + CI (`wisemem check` / `action.yml`) to verify graph/prompt changes before merging. |
| **Supermemory** | Low-latency personal/agent knowledge retrieval and context API | Keep Supermemory for fast runtime context lookup; use Wise Memory so engineers and coding agents stop retrying failed prompt/code fixes. |
| **Cognee** | Local-first knowledge-graph memory pipelines over documents & interactions | Keep Cognee for structured document/entity graphs; use Wise Memory to log test-measured pipeline or prompt iterations in `./sim-log`. |
| **claude-mem** | Automatic coding-session memory capture for Claude Code | Keep `claude-mem` for session continuity; use Wise Memory (`wisemem why` or opt-in `PreToolUse` hook) for exact file/case experiment outcomes without digging through chat transcripts. |
| **OpenMemory** | Local/MCP cross-IDE developer memory server | Keep OpenMemory for cross-IDE preferences and notes; run `wisemem-mcp --read-only` beside it for exact prediction/measurement history. |
| **`MEMORY.md` / `CLAUDE.md` / `AGENTS.md` / Cursor rules** | Human-curated repo rules, architecture notes, and coding instructions | When kept in its own `--store` directory (default `./sim-log`), core `wisemem` writes only inside `--store` (and `wisemem scan` is strictly read-only on `--repo`). `NothingOutsideTheStoreTest` verifies every fixture file under `$HOME` remains byte-identical and no files are added outside `--store` (a filesystem diff test checks mutations, not reads). |
| **Any custom vector / SQL / Obsidian memory store** | Custom RAG notes, Postgres/SQLite memory, personal vaults | When given its own `--store` directory (do not point `--store` at another tool's data directory), Wise Memory coexists alongside any memory layer because its core writes stay strictly inside `--store`. |

### Concrete Side-by-Side Patterns

#### Alongside Mem0 (Python agent stack)

```python
from pathlib import Path
from mem0 import Memory
from wisemem import why

# 1. Mem0 handles runtime user/session memory as usual.
memory = Memory()
user_context = memory.search("billing escalation preferences", user_id="user_42")

# 2. When a developer or coding agent improves the prompt or code handling that flow,
#    Wise Memory answers what was already tried on those files/cases without touching Mem0.
prior = why(Path("sim-log"), files=["prompts/billing.md"])
```

#### Alongside Honcho (Peer & session memory)

- Use **Honcho** at runtime to understand user/peer state, tone preferences, and session history.
- Use **Wise Memory** during engineering and evaluation cycles: when you edit a system prompt, tool schema, or retrieval pipeline based on failed sessions, log `wisemem predict` before running the replay suite and `wisemem measure` after.
- Honcho's workspace/sessions and Wise Memory's `./sim-log` never write to each other's stores.

#### Alongside Coding-Agent Memory (`MEMORY.md`, `CLAUDE.md`, `claude-mem`)

- Keep your existing coding-agent memory and instructions untouched.
- Optionally add `adapters/skill/SKILL.md`, a `PreToolUse` hook (`wisemem-agent`), or the read-only MCP server (`wisemem-mcp --read-only`) so the agent checks `./sim-log` before editing a file or repeating an abandoned attempt.

---

## Opt-In Companion Authority Matrix

The core CLI (`wisemem`) writes **only** inside `--store` (with `wisemem scan` strictly read-only on `--repo`) and makes no network calls. Companion entry points are strictly opt-in and each has explicit boundaries:

| Entry point | Store access | Other filesystem access | Network |
| --- | --- | --- | --- |
| `wisemem` (core) | Read/write strictly inside `--store` | Reads only explicitly named `--results` / `--baseline` files (and `scan` reads git history/manifests inside a standalone `--repo` read-only) | None |
| `wisemem-agent pre-edit` / `session-start` | Read-only on `--store` (silent 0 bytes if absent or clean) | Reads stdin JSON and parses local harness config files in `$HOME` (<= 256 KiB, refuses symlinks; skipped with `--no-home-config`) solely to extract whitelisted non-secret model/effort keys without emitting secrets | None |
| `wisemem-agent discover` | None | Read-only inspection of installed harnesses, local harness config files in `$HOME` (extracting only whitelisted model/effort/hook/skill keys, never emitting secrets), global skills directories, and `AGENTS.md` presence | None |
| `wisemem-agent hook-config` | None | Stdout only by default; writes ONLY to `--write <path>` when explicitly passed (`--target claude-code|codex-hooks|gemini|agents-md|skill-md`) | None |
| `wisemem-agent init` | None | Dry-run by default; with `--apply`, writes idempotent `AGENTS.md` block, native hook configs for Claude Code / Codex / Gemini CLI, and `<skills-dir>/wisemem/SKILL.md` for installed OpenClaw / Hermes / Pi / OpenCode / Goose (`dir_fd` + `O_NOFOLLOW` + `flock`) | None |
| `wisemem-agent record` | Writes measured attempt inside `--store` | Reads explicitly named `--results` / `--baseline` files and local harness config (skipped with `--no-home-config`); for `go-test` / `node-test`, writes temporary converted `eval-json` files in a private `TemporaryDirectory` cleaned up before returning | None |
| `wisemem-agent sync` | Read + transactional `import_attempt` inside `--store` | None | HTTPS client to `--remote` (HTTP on loopback only unless `--allow-insecure-http`) |
| `wisemem-agent upgrade-plan` | Read-only on `--store` | Parses local harness config in `$HOME` for active model when `--reference` is omitted (skipped with `--no-home-config`) | None |
| `wisemem-mcp` | Read-only with `--read-only`; read/write otherwise | Path-based result reads **disabled by default**; optional `--allow-results-dir <dir>` confines reads with `dir_fd` + `O_NOFOLLOW` + `O_NONBLOCK` + 2 MiB cap | None (stdio JSON-RPC 2.0) |
| `wisemem-convert` | None | Reads only `--input` (<= 16 MiB, regular file, no-follow traversal) and writes atomically only to `--output` via a private `0o700` same-filesystem staging directory (same-UID processes with write access to `--output`'s parent remain in the local user's trust boundary) | None |
| `wisemem-server` | Read + transactional `import_attempt` inside `--store` | None | Local HTTP server (put behind TLS reverse proxy for non-loopback) |

---

## Universal Setup (`wisemem-agent discover` & `wisemem-agent init`)

Auto-discover installed coding agents on your machine (**Claude Code**, **Codex**, **Gemini CLI**, **Antigravity / Gemini Neon**, **OpenClaw**, **Hermes**, **Pi**, **OpenCode**, **Goose**, **Kimi Code**, **Grok CLI**, **Cursor**, **Windsurf**, **Continue**, **Aider**, plus generic model env vars for any other agent or model) and inspect which model each is configured to run (read-only; parses local settings files <= 256 KiB refusing symlinks and extracts only whitelisted model/effort/hook/skill keys, never emitting secrets):

```bash
wisemem-agent discover
```

Preview what Wise Memory will wire (dry-run by default; writes nothing):

```bash
wisemem-agent init --scope project   # repo AGENTS.md + project-local hooks for detected agents
wisemem-agent init --scope both      # also global hooks (~/.claude, ~/.codex, ~/.gemini) + SKILL.md (OpenClaw, Hermes, Pi, OpenCode, Goose)
```

Apply idempotently (safe to re-run whenever you install a new agent in the future):

```bash
wisemem-agent init --scope project --apply
# or globally across all repos on your workstation:
wisemem-agent init --scope both --apply
```

What gets wired automatically for each harness:
- **Universal (`AGENTS.md`):** idempotent `<!-- wisemem:start --> ... <!-- wisemem:end -->` block read by Antigravity (Gemini Neon), Codex, Claude Code, Gemini CLI, OpenClaw, Hermes, Pi, Kimi Code, Grok CLI, Cursor, OpenCode, Goose, Windsurf, Continue, Aider, and any other `AGENTS.md`-compatible tool (instruction-file-only tools depend on the agent honoring `AGENTS.md` / `GEMINI.md` and running `session-start` once when `./sim-log` exists).
- **Skill-first open-source agents (`~/.openclaw/skills`, `~/.hermes/skills`, `~/.pi/agent/skills`, `$XDG_CONFIG_HOME/opencode/skills`, `$XDG_CONFIG_HOME/goose/skills`):** safe, idempotent `wisemem/SKILL.md` (`hook-config --target skill-md`) wired automatically by `--scope global` / `--scope both` (creating missing non-symlink harness/skills directories under existing ancestors, or reporting an explicit `skipped` action if an ancestor is missing or symlinked).
- **Model detection precedence & honest limit:** `detect_runtime` resolves `--model` / `WISEMEM_MODEL` → hook stdin `model` payload (when provided) → harness/provider env vars → local harness default config (`source: "home-config"`). If a harness neither supplies stdin `model` nor updates config/env during an ephemeral in-session `/model` override, pass `--model` or `WISEMEM_MODEL`.
- **Claude Code (`.claude/settings.local.json` / `~/.claude/settings.json`):** native `SessionStart` (`session-start --output claude-hook-json --fail-open`) + `PreToolUse` on `Edit|Write|MultiEdit` (`pre-edit --output claude-hook-json --fail-open`).
- **Codex (`.codex/hooks.json` / `~/.codex/hooks.json`):** native `SessionStart` (`session-start --output codex-hook-json --fail-open`, which emits the exact `Flagged files` index so Codex only runs `pre-edit` on flagged files) + optional read-only `wisemem-mcp` (`hook-config --target codex`).
- **Gemini CLI (`.gemini/settings.json` / `~/.gemini/settings.json`):** native `BeforeAgent` (`session-start --output gemini-hook-json --fail-open`) + `BeforeTool` on `write_file|replace` (`pre-edit --output gemini-hook-json --fail-open`).

All hooks default to **risk-only gating** (`--mode risk-only`): they output **0 bytes** (`{}` for Gemini) when `./sim-log` is absent or no dropped attempts, audit-flagged kept attempts (regressions, kept-without-fix, late predictions, uncommitted edits), or unverified cross-model drift apply.

When recording a test-measured change, use `wisemem-agent record` so your active harness & model are stamped automatically with zero manual flags:

```bash
wisemem-agent record <attempt-id> --results after.xml --baseline before.xml --format junit --kept
```

## Claude Code (`PreToolUse` & `SessionStart` Hooks)

Print the hook snippet to inspect it (modifies nothing):

```bash
wisemem-agent --store ./sim-log hook-config --target claude-code
```

Optionally merge it into a project-scoped Claude settings file (explicit `--write` required; refuses symlink targets/ancestors, preserves the opened file's permissions, and performs best-effort concurrent-edit detection — external editors that do not share the directory `flock` can still race with replacement):

```bash
wisemem-agent --store ./sim-log hook-config --target claude-code --write .claude/settings.json
```

When Claude Code invokes `Edit`, `Write`, or `MultiEdit`:
- `wisemem-agent pre-edit` reads the hook payload on stdin, resolves paths strictly inside `--repo-root` (silently ignoring paths outside the repo such as `~/.claude/CLAUDE.md`), and runs `why()` against `--store`.
- If nothing in `--store` matches those files, it emits **empty stdout** (`exit 0`) so it adds zero prompt noise.
- If attempts match, it emits a `PreToolUse` `additionalContext` block prefixed with an untrusted-data framing header. `--fail-open` ensures store errors are logged to stderr and never block editing.

---

## Codex, Cursor, Claude Desktop & Any MCP Client (`wisemem-mcp`)

Print a read-only MCP config snippet for Codex:

```bash
wisemem-agent --store ./sim-log hook-config --target codex
```

Run directly over stdio:

```bash
# Recommended default for agents: strictly read-only
wisemem-mcp --store ./sim-log --read-only

# Full read/write with inline results_doc/baseline_doc only (no host filesystem reads)
wisemem-mcp --store ./sim-log

# Opt-in confined directory for path-based JUnit/eval-json reads
wisemem-mcp --store ./sim-log --allow-results-dir ./eval-reports
```

- Speaks newline-delimited JSON-RPC 2.0 (`2025-03-26` and `2024-11-05`) and requires `initialize` before `tools/list` or `tools/call`.
- `--read-only` removes write tools from `tools/list` **and** refuses them at dispatch.
- Path-based `results_path`/`baseline_path` arguments are **disabled by default** (even in `--read-only` mode). Use inline `results_doc`/`baseline_doc` (<= 256 KiB each; `results_doc` **must** include an explicit UTC `measured_at` timestamp so timing is never fabricated from materialization time) or pass `--allow-results-dir <dir>` explicitly.

---

## Converting Eval Exports (`wisemem-convert`)

Because eval platforms evolve export schemas across plans and versions, `wisemem-convert` does not hardcode undocumented vendor JSON layouts. Instead it ships three strict, validated formats (`case-map`, `rows` JSON/JSONL, and `csv`) with explicit field mapping flags.

Every conversion:
- Refuses duplicate JSON keys, duplicate case names, duplicate CSV headers, `NaN`/`Infinity`, booleans in score fields, and missing/null/unknown statuses.
- Records the SHA-256 of the raw input file as `source_sha256` and marks CLI-supplied `benchmark`, `revision`, `instrument`, and `labels` entries in `stated_by_author`.
- Supports `case-map`, `rows`, `csv`, `go-test` (`go test -json` NDJSON, including `-count=N` flaky share details), and `node-test` (`node --test --test-reporter=tap`).
- Validates the exact staged bytes through `wisemem.readers._parse_eval_document_bytes` before atomic replacement.
- Pass `--measured-at YYYY-MM-DDTHH:MM:SSZ` from the original eval run whenever available; if omitted, `wisemem` falls back to the converted file's mtime (conversion time, not original run time).

### Recipe Examples (Adapt Field Names to Your Export)

#### 1. Exported JSON/JSONL rows with boolean pass/fail (e.g. Agnost AI, custom replay packs)

```bash
wisemem-convert rows \
  --input replay-export.jsonl \
  --output candidate.eval.json \
  --evaluator-id replay-eval \
  --benchmark-id voice-hangup-pack-v1 \
  --case-field case_id \
  --passed-field passed \
  --label model=gpt-5 \
  --candidate-ref "$(git rev-parse --short HEAD)" \
  --measured-at 2026-04-12T10:30:00Z
```

#### 2. Exported JSON object wrapping a rows array with numeric scores (e.g. Braintrust / Langfuse / LangSmith exports)

```bash
wisemem-convert rows \
  --input eval-export.json \
  --rows-key results \
  --output candidate.eval.json \
  --evaluator-id eval-platform \
  --benchmark-id support-qa-2026 \
  --case-field metadata.case_name \
  --score-field scores.correctness \
  --threshold 0.8 \
  --direction gte \
  --label model=claude-sonnet-4 \
  --measured-at 2026-04-12T10:30:00Z
```

#### 3. CSV export from any eval dashboard or spreadsheet

```bash
wisemem-convert csv \
  --input run.csv \
  --output candidate.eval.json \
  --evaluator-id eval-csv \
  --benchmark-id billing-eval \
  --case-field case \
  --status-field status \
  --detail-field share \
  --measured-at 2026-04-12T10:30:00Z
```

#### 4. Simple case-map JSON (`{"case_a": "pass", "case_b": "fail"}` or `{"cases": {...}}`)

```bash
wisemem-convert case-map \
  --input summary.json \
  --output candidate.eval.json \
  --evaluator-id custom-eval \
  --benchmark-id regression-v2
```

Then pass the converted baseline and candidate files straight to `wisemem measure` or `wisemem check`:

```bash
wisemem measure <attempt-id> --format eval-json \
  --results candidate.eval.json --baseline baseline.eval.json \
  --kept --note "fixed account-number pause without regressing silence timeout"
```

---

## Model-Upgrade Workbench (`wisemem-agent upgrade-plan`)

When moving from `model-a` to `model-b` (or changing evaluators/benchmarks):

1. Generate a read-only re-verification checklist directly — `--reference` is optional (omitting it auto-detects your active runtime model and lists kept workarounds verified only under other models):

```bash
wisemem-agent --store ./sim-log upgrade-plan --output markdown
# or compare against an explicit measured reference attempt:
wisemem-agent --store ./sim-log upgrade-plan --reference <ref-attempt-id> --output markdown
```

The plan lists:
- Kept attempts measured in a different setting from `<ref-attempt-id>` (grouped without claiming they are obsolete or safe to remove),
- Unique files and previously fixed cases for human review,
- Shell-quoted `wisemem predict` templates (only for groups that actually had previously fixed cases),
- Any overlapping `flagged_kept` attempts that also warrant human review.

---

## Team Sync & Self-Hosted Server

See [`docs/SELF_HOSTING.md`](SELF_HOSTING.md) for running `wisemem-server` (locally or in Docker behind a TLS reverse proxy), configuring separate read/write tokens, syncing with `wisemem-agent sync`, backups, and GitHub webhooks.
