# Changelog

## 1.0.0

First stable public release of **Wise Memory — Self-Improvement Memory (`wisemem`)**: expands automatic harness & model discovery across **15 coding-agent ecosystems** (including **OpenClaw**, **Hermes**, **Pi**, **OpenCode**, **Goose**, **Kimi Code**, **Grok CLI**, **Claude Code**, **Codex**, **Gemini CLI**, **Antigravity / Gemini Neon**, **Cursor**, **Windsurf**, **Continue**, and **Aider**, plus generic model env vars for any other/future agent or provider) and adds safe, idempotent global `SKILL.md` auto-wiring for skill-first open-source harnesses. Core `wisemem` remains strictly store-only with zero external dependencies.

### Added

- **Universal OSS & multi-provider harness/model auto-discovery (`src/wisemem_agent/detect.py`):**
  - Stdlib O(n) JSON5 subset reader (comments, single-quoted strings, line continuations, `\xHH`, trailing commas, unquoted keys, hex/leading-decimal/special numbers) for **OpenClaw** (`~/.openclaw/openclaw.json` `agents.defaults.model.primary` & `agents.list`) and **OpenCode** (`opencode.json` / `opencode.jsonc`, honoring `XDG_CONFIG_HOME`).
  - Zero-dependency stdlib YAML model extractor (strict double-quoted escape decoding via `json.loads`, rejecting unrecognized escapes rather than mangling names) for **Hermes** (`~/.hermes/config.yaml` `model.{provider,default}` + inline flow maps), **Goose** (`$XDG_CONFIG_HOME/goose/config.yaml`), and **Aider** (`~/.aider.conf.yml`).
  - TOML & JSON readers for **Kimi Code** (`~/.kimi-code/config.toml` / `~/.kimi/config.toml`), **Grok CLI** (`~/.grok/config.toml`), **Pi** (`~/.pi/agent/settings.json` / `PI_CODING_AGENT_DIR`), **Cursor**, and **Continue** (plus `CONTINUE_SESSION_ID`/`CONTINUE_MODEL` env support). Where a harness does not pass a live session model via hook stdin or env vars, `detect_runtime` falls back to its configured default model in local config (`source: "home-config"`) unless `--model` / `WISEMEM_MODEL` is supplied.
  - Generic model env var fallback (`AGENT_MODEL`, `LLM_MODEL`, `ANTHROPIC_MODEL`, `OPENAI_MODEL`, `OPENROUTER_MODEL`, `OLLAMA_MODEL`, `DEEPSEEK_MODEL`, `QWEN_MODEL`, `XAI_MODEL`, `MISTRAL_MODEL`, `BEDROCK_MODEL`, `VERTEX_MODEL`) so any local, open-weights, or future agent works without harness-specific code.
- **Safe `SKILL.md` generator & installer (`build_skill_md`, `write_skill_file`, `write_skill_md`, `hook-config --target skill-md`):**
  - `wisemem-agent init --scope global|both --apply` automatically installs/updates `<skills-dir>/wisemem/SKILL.md` for installed **OpenClaw**, **Hermes**, **Pi**, **OpenCode**, and **Goose** harnesses (creating missing non-symlink harness/skills directories under existing ancestors, or reporting an explicit `skipped` action with reason if an ancestor is missing or symlinked) alongside native hooks for Claude Code, Codex, and Gemini CLI and universal `AGENTS.md`.
  - Uses `dir_fd` + `O_NOFOLLOW` + directory `flock` + best-effort SHA-256 concurrent-edit check (external editors that do not share the directory `flock` can still race with atomic `os.replace`), refuses to overwrite unrelated non-wisemem files, preserves all existing frontmatter and trailing user notes on updates (replacing only the fenced `<!-- wisemem:start --> ... <!-- wisemem:end -->` block), and never duplicates YAML frontmatter.

## 0.7.0

Adds harness-agnostic runtime model detection & installed-agent auto-discovery across **Claude Code**, **Codex**, **Gemini CLI**, **Antigravity (Gemini Neon)**, and universal **`AGENTS.md`**, upgrades pre-edit and session-start hooks to **zero-noise compact risk-only gating** (0 bytes when clean), adds automatic model-stamping (`wisemem-agent record`), and makes `wisemem-agent upgrade-plan` work automatically without requiring `--reference`. Core `wisemem` remains strictly store-only (never touches `$HOME` or `AGENTS.md`).

### Added

- **Harness-agnostic runtime & agent auto-discovery (`src/wisemem_agent/detect.py`, `wisemem-agent discover`):** strictly read-only, symlink-refusing detection of the active `(harness, model, effort)` across Claude Code, Codex (including active `[profiles.*]`), Gemini CLI, Antigravity (`Gemini 4 Neon`), and generic/future harnesses (`CURSOR_*`, `OPENCODE_*`, `AIDER_*`, `WINDSURF_*`, `AGENT_MODEL`, `LLM_MODEL`), parsing local settings files (<= 256 KiB; skipped with `--no-home-config`) solely for whitelisted model/effort/hook keys without emitting secrets; discards outer-harness env model/effort when a different inner harness is selected.
- **Low-noise automatic model-switch `session-start` (`sim.session_start.v1`) & upgraded risk-only `pre-edit`:** outputs **0 bytes** (`{}` for Gemini JSON hooks) whenever `--store` does not exist or no dropped attempts, audit-flagged kept attempts (all four core audit flags), or unverified cross-model drift apply; requires strictly later (`>`) covering clean kept runs (matching problem, evaluator, benchmark, files, and passing cases) before clearing model-drift alerts or dropped regression traps; emits a `Flagged files` startup index for harnesses without native `PreToolUse` hooks; handles malformed/deeply nested configs cleanly under `--fail-open`; resolves relative `--store` against non-symlink payload `cwd` for global hooks.
- **Universal zero-manual setup (`wisemem-agent init`, `sim.init.v1` & `hook-config --target claude-code|codex|codex-hooks|gemini|agents-md|all`):** dry-run by default; with `--apply`, auto-discovers installed agents and idempotently wires universal `AGENTS.md` (`<!-- wisemem:start --> ... <!-- wisemem:end -->`) plus native project/global hooks for Claude Code, Codex, and Gemini CLI using `dir_fd` + `O_NOFOLLOW` + `flock` + atomic replace.
- **Zero-manual model-stamping recorder (`wisemem-agent record`):** wraps `eval-json`, `junit`, `go-test`, and `node-test` measurements while auto-stamping `labels.model`, `labels.harness`, and `labels.effort` from `detect_runtime()`.
- **Auto-detected `wisemem-agent upgrade-plan`:** `--reference` is now optional; omitting it auto-detects the active model and generates the re-verification checklist directly.

## 0.6.0

Completes the clean brand/package rename to **`wisemem`** (*Wise Memory — Self-Improvement Memory*), adds Day-1 read-only git risk & test-runner scanning (`wisemem scan`), adds `go-test` and `node-test` converters to `wisemem-convert`, and expands the empirical benchmark suite with real historical reverted PRs from **OpenClaw**, **FastAPI**, **Pydantic**, and **HTTPX** plus Day-1 scans across **10 real repos** (including **Skysay** and **Unigox**).

### Changed

- **Clean rename to `wisemem`:** `pyproject.toml` package name is now `wisemem`, core module moved from `src/sim_memory` to `src/wisemem` (exporting `WisememError = SimError`), and the legacy `sim-mem` CLI alias was removed so users see one canonical CLI (`wisemem` + opt-in companions `wisemem-agent`, `wisemem-mcp`, `wisemem-convert`, `wisemem-server`). Existing `sim.attempt.v1`, `sim.eval_result.v2`, and `./sim-log` store files remain 100% readable without migration.

### Added

- **Day-1 read-only `wisemem scan` (`sim.scan.v1`):** inspects non-merge git commit history inside a standalone repository root `--repo` (writing zero files anywhere; rejecting linked `.git` files, external object alternates, and `[include]` config blocks; isolating Git with `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=os.devnull`, `GIT_NO_LAZY_FETCH=1`, per-scheme `protocol.*.allow=never`, stripped `GIT_*` env vars, and `GIT_CEILING_DIRECTORIES` so it never reads external metadata/config, climbs into parent directories, or triggers lazy network fetches; verified by `NothingOutsideTheStoreTest` and `tests/test_v060.py`) to surface revert/rollback commits, repeat-fix hotspot files, model/prompt-churn commits, detected test runners (`pytest`, `unittest`, `vitest`, `jest`, `go-test`, `node-test`), and tailored next-step setup commands.
- **Built-in `go-test` and `node-test` converters in `wisemem-convert`:** converts `go test -json` NDJSON (including `-count=N` flaky share details and package-level failures) and `node --test --test-reporter=tap` TAP v13/v14 (nested `# Subtest:` leaf resolution, YAML diagnostic filtering, `# SKIP`/`# TODO`, `Bail out!` refusal) directly into validated `sim.eval_result.v2` documents.
- **Real Open-Source & Production Repo Benchmarks:** [`benchmarks/run_real_oss_bench.py`](benchmarks/run_real_oss_bench.py), saved JSON results [`2026-12-10-real-oss-16-trials.json`](benchmarks/results/2026-12-10-real-oss-16-trials.json), [`2026-12-10-wisemem-scan-10-repos.json`](benchmarks/results/2026-12-10-wisemem-scan-10-repos.json), and expanded [`docs/BENCHMARK.md`](docs/BENCHMARK.md).

## 0.5.0

Adds optional run-level metrics (`cost_usd`, `tokens`, `latency_ms`, etc.), baseline `before_counts`, the laconic before/after `%` summary command `wisemem tldr` (`sim.tldr.v1`), and an open, reproducible 70-trial live coding-agent benchmark (`benchmarks/run_live_bench.py`, `docs/BENCHMARK.md`). Existing pre-0.5.0 `sim.attempt.v1` stores stay readable; `sim.eval_result.v2` now reserves `comparison.rule: "sim-default"` for the log's built-in comparison rule.

### Changed

- **Reserved `comparison.rule: "sim-default"` in `sim.eval_result.v2`**: evaluator-supplied `comparison` blocks can no longer reuse the built-in rule name `"sim-default"` (existing pre-0.5.0 attempt files on disk without `before_counts` remain readable).

### Added

- **Optional run metrics in `sim.eval_result.v2` & `sim.attempt.v1`**: `metrics` accepts up to 20 finite non-negative numeric run metrics (e.g. `cost_usd`, `tokens`, `latency_ms`); common baseline/candidate metrics are stored on `measured.metrics` as `{"before": ..., "after": ...}` (no redundant derivable fields) and displayed with `%` deltas in `wisemem view` and `wisemem tldr`. `wisemem-convert` accepts repeatable `--metric KEY=NUM`.
- **Optional `before_counts` on new measurements**: recorded in `measured.before_counts` and validated against full status-transition invariants (including built-in `sim-default` completeness and reserving `sim-default` against custom comparison rules); legacy v0.2–v0.4 attempts without `before_counts` stay valid and display `after% pass` conservatively.
- **`tldr` (`sim.tldr.v1`) across CLI, MCP & Team Server**: `wisemem tldr` / `sim-mem tldr` (covered by `NothingOutsideTheStoreTest`), read-only `wisemem_tldr` MCP tool, and `GET /v1/tldr` on `wisemem-server` emit laconic before/after `%` and metric delta bullets split honestly into **What hurt or didn't help** and **What worked**.
- **Reproducible 70-trial live coding-agent benchmark**: [`benchmarks/run_live_bench.py`](benchmarks/run_live_bench.py), per-trial summary JSON [`benchmarks/results/2026-12-10-live-70-trials.json`](benchmarks/results/2026-12-10-live-70-trials.json), and [`docs/BENCHMARK.md`](docs/BENCHMARK.md).

## 0.4.0

Adds opt-in companion packages for coding-agent hooks, confined stdio MCP, additive bidirectional team sync, model-upgrade re-verification checklists, strict eval-export converters, and a self-hosted team server + read-only Web Timeline UI — all zero-dependency (Python 3.11+ stdlib only) while keeping core `sim_memory` (`wisemem` / `sim-mem`) untouched in store-only isolation.

### Added

- **Transactional attempt import in core (`sim_memory`)**: `validate_attempt`, `attempt_sha256`, `ConflictError`, and `import_attempt(..., expected_sha256=..., allow_create=..., max_attempts=...)` for safe, lock-serialized replication that upgrades unmeasured -> measured only when every prediction field matches identically and never silently overwrites conflicting amendments or measurements.
- **Coding-agent companion (`wisemem-agent` / `wisemem_agent`)**:
  - `pre-edit` (`sim.pre_edit.v1`): read-only pre-edit hook briefing with strict `--repo-root` containment, bounded stdin, quiet empty output on zero matches, untrusted-data framing header, and `--fail-open`.
  - `hook-config`: prints `shlex.quote`-escaped Claude Code `PreToolUse` or Codex read-only MCP config snippets; writes only when `--write <path>` is explicitly provided (with `dir_fd` + `O_NOFOLLOW`, opened-file permission preservation, and best-effort concurrent-edit detection).
  - `sync` (`sim.sync.v1`): HTTPS-enforced (loopback HTTP allowed unless `--allow-insecure-http`), no-redirect, token-redacted, snapshot-verified keyset-paginated (`store_etag` + `after`) bidirectional additive sync using `ETag` / `If-Match` / `If-None-Match`.
  - `upgrade-plan` (`sim.upgrade_plan.v1`): read-only model-upgrade re-verification checklist built on `audit(reference_id=...)` with shell-quoted `wisemem predict` templates and overlapping `flagged_kept` human-review items in text, Markdown and JSON outputs.
- **Confined stdio MCP server (`wisemem-mcp` / `wisemem_agent.mcp`)**: JSON-RPC 2.0 (`2025-03-26`, `2024-11-05`), required `initialize`, raw-byte bounded 1 MiB frames, duplicate-key and non-finite number (`NaN`/`Infinity`/`1e999`) rejection, strict exact types (`type(kept) is bool`), `--read-only` enforced at dispatch, and path-based result reads disabled by default (inline `results_doc`/`baseline_doc` <= 256 KiB requiring explicit `measured_at` on `results_doc`, or explicit `--allow-results-dir <dir>` with `dir_fd` + `O_NOFOLLOW` + `O_NONBLOCK` + mtime preservation + 2 MiB cap).
- **Strict eval-export converters (`wisemem-convert` / `wisemem_cloud.converters`)**: `case-map`, `rows` (JSON array, object `--rows-key`, or JSONL), and `csv` -> validated `sim.eval_result.v2` with raw `source_sha256`, explicit `stated_by_author` mapping, duplicate/non-finite/bool-score/aliasing/symlink/FIFO refusal via `dir_fd` + `O_NOFOLLOW`, and open-descriptor validation before atomic replacement.
- **Self-hosted team server & read-only Web UI (`wisemem-server` / `wisemem_cloud.server`, `Dockerfile`, `docs/SELF_HOSTING.md`)**: POSIX `flock` requirement, distinct >=32-char read/write bearer tokens (constant-time comparison), `Host` allowlist (DNS rebinding defense), bounded worker semaphore, per-socket timeouts, `Connection: close`, security headers (`CSP`, `X-Frame-Options: DENY`, `nosniff`, `no-store`), byte-bounded snapshot-verified keyset-paginated `/v1/attempts`, conditional `PUT /v1/attempts/<id>`, `/v1/why`, `/v1/check/<id>`, `/v1/audit`, `POST /v1/pr-files-why`, raw-bytes HMAC-SHA256 `POST /v1/webhook/github` with required `X-GitHub-Delivery` for best-effort in-memory duplicate detection, unauthenticated `/healthz`, XSS-escaped read-only HTML timeline at `/`, and graceful `SIGTERM`/`SIGINT` shutdown.
- **Integration & coexistence docs (`docs/INTEGRATIONS.md`, updated `README.md`, `docs/EXPLAINER.md`, `adapters/skill/SKILL.md`)**: explicit coexistence patterns and positioning alongside **Mem0**, **Honcho**, Zep, Letta, `claude-mem`, `MEMORY.md`, `AGENTS.md`, and any other memory solution.

## 0.3.0

Adds targeted read-only querying, CI policy checks, explicit-reference setting-drift audits, symlink hardening and the `wisemem` CLI alias (Wise Memory) while keeping `sim-mem`, `sim.attempt.v1`, `sim.eval_result.v2` and `./sim-log` unchanged.

### Added

- **`wisemem` CLI alias** alongside `sim-mem` in `pyproject.toml`. Invoking `sim-mem` preserves its help, version and error prefix; invoking `wisemem` displays `wisemem`.
- **`why` (`sim.why.v1`)**: targeted read-only lookup by `--file`, `--case` and/or `--problem` (exact OR matching, validated before store access), grouped by `Kept by author`, `Dropped by author` and `Not measured`, with `--output text|markdown|json`.
- **`check` (`sim.check.v1`)**: read-only check of a recorded, live-compared (`--results` + `--baseline`) or unmeasured attempt with explicit `evidence_state` (`recorded` / `live` / `unmeasured`), strict policy gates (`--fail-on-regression`, `--fail-on-missed`, `--fail-on-late-prediction`, `--fail-on-unmeasured`, `--fail-on-kept-without-fix`), chronology-labeled `related_attempts`, and exit codes `0` (pass), `1` (gate fail) and `2` (error or inapplicable gate).
- **`audit` (`sim.audit.v1`)**: read-only store audit with optional explicit `--reference <attempt>` comparing `evaluator`, `benchmark`, `instrument` and `labels` as separate namespaces, plus non-exclusive `flagged_kept`, `unmeasured` (evaluator unknown) and `dropped_by_problem` lists.
- **Hardened read-only GitHub Action (`action.yml` + `scripts/run_action.py`)** and workflow example (`docs/examples/wisemem-pr-check.yml`): runs via `python3 -I -B` strictly from `$GITHUB_ACTION_PATH/src`, passes all inputs via environment variables, escapes untrusted Markdown/HTML, writes `$GITHUB_STEP_SUMMARY` and preserves exact exit codes.
- **Symlink rejection** for symlinked store directories and symlinked entries/targets inside the store.
- **Technical explainer** (`docs/EXPLAINER.md`) and updated optional agent skill (`adapters/skill/SKILL.md`).

## 0.2.0

The package has one job now: an experiment log for changes measured by a test. It sits beside whatever memory a project uses and replaces none of it. Nothing from 0.1.0 is kept for compatibility, and a 0.1.0 store is not read.

### Removed

- **Migration** (`sim-mem migrate`, `sim_memory.migrate`): importing other tools' memory files.
- **Directives** (`sim-mem directive`, `directives.json`, the `sim_directive_*` tools): standing facts and preferences. That is an agent memory's job.
- **Claude Code session hooks** (`adapters/claude_hooks`), the **Hermes plugin** (`adapters/hermes_plugin`) and the **OpenClaw skill** (`adapters/openclaw`).
- **MCP server** (`sim-mem-mcp`, `sim_memory.mcp_server`). Every tool duplicated a command of `sim-mem`.
- **Carry** (`sim-mem carry`), **problem merge** (`sim-mem merge`), **render modes** (`sim-mem render`, `--problem-only`), **audit**, **init** and the **quarantine**. A run that cannot be compared is now refused and nothing is recorded.
- **The store lock** (`sim_memory.locking`) and the four shared JSON files (`ledger.json`, `proposals.json`, `quarantine.json`, `directives.json`). The store is one file per attempt.
- **Project-specific readers** (`replay-pack`, `workflow-replay`) and `sim_memory.ingesters`. A project converts its own results to the evaluation JSON document.
- **The global store** in the home directory and the `SIM_STORE_DIR` variable. The store is `./sim-log` or `--store`.
- **`--allow-private-prose` and the private-text check.** Text is no longer checked for paths, addresses, phone numbers or keys; the store keeps what it is given.
- **The benchmark** (`evals/`, `docs/EVALUATION.md`) and its numbers in the README. It measured the removed parts.

### Changed

- `sim-mem propose` and `sim-mem ingest` are `sim-mem predict` and `sim-mem measure`. `measure` requires `--kept` or `--dropped`.
- The evaluation JSON document is `sim.eval_result.v2` with a closed set of keys. `sim.eval_result.v1` is refused.
- A JUnit case is `classname::name` exactly as the report writes it, spaces and punctuation included. Nothing is replaced. A case name is any one line of printable text; ids and keys stay plain identifiers.
- Measured and decided are separate fields, and the view says when a change was kept although nothing predicted was fixed.

### Added

- `sim-mem amend` and `sim-mem withdraw` for a prediction that is not measured yet.
- The view flags a prediction written after the results, an attempt measured in a different setting from the newest, and a tree with uncommitted edits.
- An evaluator may supply its own verdict on what regressed (`comparison`). What was fixed is always read from the statuses of the two runs.
- Any file in the store that is not an attempt, or whose fields have the wrong type, is an error that names the file.
- A test that every command leaves the memory and settings files of a fixture home byte-identical and adds nothing outside the store.
