# Changelog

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
