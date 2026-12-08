import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first balanced JSON-like object (handles fences, prefixes, inner quotes)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Only remove literal backslashes that were escaping the JSON delimiters themselves
    json_str = re.sub(r'\\\\(["\\/bfnrt])', r'\1', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    lines = payload.splitlines(keepends=False)
    chunks: List[str] = []
    for line in lines:
        if not line:
            chunks.append('ENTER')
            continue
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
    if payload.endswith('\n'):
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors or tracebacks; allow clean zero-command idle when task_complete."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    if last.get('error') and 'JSON' in str(last.get('error', '')):
        return False, "Parse error in history"
    content = str(last.get('output', '')) + str(last.get('response', ''))
    if 'Traceback' in content or 'Error:' in content:
        return False, "Traceback or error detected"
    # Zero-command idle is allowed only when task is marked complete
    if last.get('cmd') == '' and proposed_finish.get('task_complete', False):
        return True, ""
    if not content.strip():
        return False, "Zero commands detected"
    return True, ""