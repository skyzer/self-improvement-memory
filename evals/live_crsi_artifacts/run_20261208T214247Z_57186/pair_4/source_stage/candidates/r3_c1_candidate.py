import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON-like object, handling fences, prefixes, and inner (escaped) quotes
    # Pattern: { ... } with balanced content allowing escaped quotes inside strings
    match = re.search(r'(\{(?:[^{}]|(?R))*\})', text, re.DOTALL)
    if not match:
        # Fallback: strip common markdown fences and retry
        text = re.sub(r'^```(?:json)?\s*|```\s*$', '', text, flags=re.MULTILINE).strip()
        match = re.search(r'(\{(?:[^{}]|(?R))*\})', text, re.DOTALL)
        if not match:
            return json.loads(text)  # let it raise
    json_str = match.group(1)
    # Minimal cleanup for any residual outer artifacts
    json_str = re.sub(r'^[^\{]*(\{.*\})[^\}]*$', r'\1', json_str, flags=re.DOTALL)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    if '\n' in payload:
        lines = payload.splitlines(keepends=False)
        chunks = []
        for line in lines:
            if line.strip():
                chunks.append(line)
            chunks.append('ENTER')
        if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    return [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    # Check for parse errors or tracebacks
    last = turn_history[-1]
    if last.get('type') == 'error' or 'parse' in str(last).lower() or (isinstance(last.get('output'), str) and 'Traceback' in last.get('output', '')):
        return False, "Parse error or traceback in history"
    # Detect zero commands (empty cmd or no real commands issued)
    zero_cmd = False
    for entry in turn_history:
        if isinstance(entry, dict):
            cmd = entry.get('cmd', '')
            if isinstance(cmd, str) and not cmd.strip():
                zero_cmd = True
                break
            if entry.get('commands') == 0:
                zero_cmd = True
                break
    if zero_cmd and proposed_finish.get('task_complete', False):
        return False, "Zero commands detected"
    if proposed_finish.get('done', False) and not any(
        isinstance(cmd, dict) and cmd.get('tool') for cmd in turn_history
    ):
        return False, "No valid commands issued"
    return True, ""