<!-- wisemem:start -->
## Wise Memory (`wisemem`) — Automatic Model-Switch & Regression Guard

Low-noise workflow (native hooks cover Claude Code, Gemini CLI, and Codex startup; this block covers OpenClaw, Hermes, Antigravity, Pi, Kimi, Grok, Goose, Cursor, OpenCode, Windsurf, and Codex per-file edits):
- **Startup index (quiet when clean):** if `sim-log/` exists and a `SessionStart`/`BeforeAgent` hook did not already inject Wise Memory output, run once at session start:
  `wisemem-agent --store sim-log session-start --fail-open`
  (Auto-detects the active harness & model; prints nothing when clean, or lists model-switch drift, unresolved regression traps, and the exact `Flagged files` in the store.)
- **Targeted pre-edit check on flagged files:** if your harness lacks a native `PreToolUse`/`BeforeTool` hook (e.g. Codex, OpenClaw, Hermes, Antigravity, Pi, Cursor, OpenCode), check the `Flagged files` line from `session-start`: if it is a complete list, run `wisemem-agent --store sim-log pre-edit --file <path> --fail-open` only before editing listed files (or after a failed edit); if it says `TRUNCATED`, run `wisemem-agent --store sim-log session-start --output json` for the full list or run `pre-edit` before editing unlisted files. Do **not** run manual `wisemem why` on unflagged files when tests are local.
- **Recording test-measured fixes or dropped attempts:** use `wisemem-agent --store sim-log record <attempt-id> --results <after> --baseline <before> [--format junit|go-test|node-test|eval-json] --kept|--dropped --note "<why>"` so your active harness & model are stamped automatically for future model switches.
- **Strict coexistence:** `sim-log/` is an experiment log only; never modify `MEMORY.md`, Mem0, Honcho, Zep, Letta, `claude-mem`, or any other memory store.
<!-- wisemem:end -->
