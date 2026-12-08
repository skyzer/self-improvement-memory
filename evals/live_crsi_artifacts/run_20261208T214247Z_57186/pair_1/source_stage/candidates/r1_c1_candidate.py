import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON-like object (handles fences, prefixes, extra text)
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        # Fallback: try whole stripped text
        json_str = text
    else:
        json_str = match.group(1)
    # Unescape common issues inside strings (minimal fix for quotes)
    json_str = re.sub(r'(?<!\\)\"', '\\"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: try original stripped
        return json.loads(text)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    if '\n' in payload:
        # Split on newlines, add ENTER for each line
        lines = payload.rstrip('\n').split('\n')
        chunks = []
        for line in lines:
            if line:
                chunks.append(line)
            chunks.append('ENTER')
        if payload.endswith('\n'):
            chunks.append('ENTER')
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Simple chunking for long payloads
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunks.append(payload[i:i + max_chunk])
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn indicates parse error or zero commands
    if last.get('error') or last.get('commands', 0) == 0:
        return False, "Blocked: parse error or no commands"
    # Block on tracebacks in output
    output = last.get('output', '') or ''
    if 'Traceback' in output or 'Error:' in output:
        return False, "Blocked: traceback detected"
    return True, ""