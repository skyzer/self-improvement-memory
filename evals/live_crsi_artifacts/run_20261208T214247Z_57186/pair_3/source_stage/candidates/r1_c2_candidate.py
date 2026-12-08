import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Tolerates prefix text, markdown fences, and inner unescaped quotes."""
    # Strip common markdown fences and whitespace
    text = raw_text.strip()
    text = re.sub(r'^```(?:json)?\s*', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\s*```\s*$', '', text)
    # Extract first JSON-like object if surrounded by text
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if match:
        candidate = match.group(1)
        # Minimal unescape for common cases inside strings
        candidate = re.sub(r'\\(["\\])', r'\1', candidate)
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass
    # Fallback: try the stripped original
    return json.loads(text)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport.
    Splits on newlines (emitting ENTER), respects max_chunk."""
    if not payload:
        return []
    # Normalize newlines
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    lines = payload.split('\n')
    chunks: List[str] = []
    for line in lines:
        if not line and not chunks:  # skip leading empty
            continue
        if line:
            # Split long lines
            for i in range(0, len(line), max_chunk):
                chunk = line[i:i + max_chunk]
                chunks.append(chunk)
        # Every original newline becomes ENTER
        chunks.append("ENTER")
    # Remove trailing ENTER if payload didn't end with newline
    if payload and not payload.endswith(('\n', '\r')) and chunks and chunks[-1] == "ENTER":
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn indicates parse failure or empty command list
    if last.get("parse_error") or len(last.get("commands", [])) == 0:
        return False, "Blocked: parse error or zero commands"
    # Block on tracebacks in output
    output = last.get("output", "") or ""
    if "Traceback" in output or "Error:" in output:
        return False, "Blocked: traceback detected"
    return True, ""