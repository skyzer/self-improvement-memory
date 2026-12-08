---
name: self-improvement-memory
description: Track verified harness, prompt, skill, and replay-pack experiments across model and dataset shifts using SIM (arXiv:2611.18856v1).
---

# Self-Improvement Memory (SIM)

Use SIM whenever you modify an **agent harness**: system prompts, tool wrappers, parsers, completion/end-call gates, replay packs, CI/review harnesses, hooks, or reusable skills.

Keep operational facts/preferences strictly separate in `directives.json`. Never mix unverified narrative notes into verified `ledger.json`.

## Workflow

1. **Read verified SIM first (before proposing edits):**
   - Call MCP `sim_read_context(workspace="<repo>", mode="paper")` or run `sim-mem --workspace <repo> render --mode paper`.
   - Follow Appendix D.2: inspect the **domain, benchmark, and model** provenance of every attempt before relying on it. Reuse the rationale, reassess the implementation on a new model or task suite, and do not repeat tested dead ends without new evidence.

2. **Pre-commit your hypothesis BEFORE running evaluations:**
   - Call `sim_propose(...)` or `sim-mem --workspace <repo> propose --problem P# (or --new-problem "...") --what "..." --file <relpath> --predict <case_id> --benchmark <bench> --evaluator <eval> --candidate <rev>`.
   - Predictions are sealed in an immutable SHA-256 envelope (`proposals.json`). Never alter predictions after running tests.

3. **Run the objective evaluator and ingest the artifact:**
   - Run your replay pack, workflow decision replay, pytest (`--junitxml`), or benchmark harness.
   - Ingest via `sim_ingest_eval(...)` or `sim-mem --workspace <repo> ingest --proposal PROP-# --format <replay-pack|workflow-replay|pytest-junit|eval-json> --artifact <file> [--baseline-artifact <file>] [--accepted|--rejected]`.
   - Crashed, all-skip, dirty-without-digest, or instrument-mismatched runs automatically route to `quarantine.json` and never pollute verified `ledger.json`.

4. **Carrying across model or benchmark switches:**
   - Run `sim-mem --store <src> carry --dest <dst> --into-domain ... --into-benchmark ... --into-model ...`.
   - Inherited entries retain original provenance and are flagged `INHERITED_UNVERIFIED_ON_TARGET` until re-verified on the target setting.

5. **Privacy boundary:**
   - Public/git-tracked ledgers accept only opaque case IDs, enumerated statuses/judges, SHA-256 digests, relative repo paths, and sanitized prose. Never record audio, transcripts, customer names, phone numbers, emails, call IDs, secrets, or local absolute paths.
