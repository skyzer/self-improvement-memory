---
name: self-improvement-memory
description: Use Self-Improvement Memory (SIM) for verified harness, prompt, skill, and workflow optimization in OpenClaw.
---

# Self-Improvement Memory (SIM) for OpenClaw

Before changing any agent prompt, OpenClaw skill, cron/workflow harness, or switching primary models (`openai/gpt-6-astra`, `codex`, `kimi`, `minimax`):

1. Read verified SIM context for the target workspace or global OpenClaw harness store:
   ```bash
   sim-mem --store ~/.openclaw/sim render --mode paper
   ```
2. Pre-commit your hypothesis and expected passing cases BEFORE editing/testing:
   ```bash
   sim-mem --store ~/.openclaw/sim propose \
     --new-problem "<root cause hypothesis>" \
     --what "<concrete edit and rationale>" \
     --file "<relative-path>" \
     --predict "<case-id>" \
     --benchmark "<suite-id>" \
     --evaluator "<evaluator-id>" \
     --candidate "<rev-or-tag>" \
     --model "<active-model>"
   ```
3. Run the objective verifier/test suite and ingest the artifact (never self-report `fixed`):
   ```bash
   sim-mem --store ~/.openclaw/sim ingest \
     --proposal PROP-1 --format eval-json --artifact /path/to/eval.json --accepted
   ```
4. When switching models or domains, carry the verified ledger so inherited fixes carry provenance and require target re-verification:
   ```bash
   sim-mem --store ~/.openclaw/sim carry \
     --dest ~/.openclaw/sim-target \
     --into-domain "<domain>" --into-benchmark "<benchmark>" --into-model "<new-model>"
   ```
5. Store non-experimental operational rules/facts in `directives.json` (`sim-mem --store ~/.openclaw/sim directive set ...`), never inside verified `ledger.json`.
