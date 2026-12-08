import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON-like object, handling markdown fences, prefixes, etc.
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Robustly handle unescaped inner quotes and common escaping
    # First, normalize escaped inner quotes that should be literal
    json_str = re.sub(r'(?<!\\)\\"', '"', json_str)
    # Remove any literal backslashes that were over-escaped
    json_str = re.sub(r'\\\\', '\\', json_str)
    # Final safety: ensure proper JSON escaping for remaining quotes
    json_str = re.sub(r'(?<!\\)"(?=(?:[^"]*"[^"]*")*[^"]*$)', '\\"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: try original cleaned version
        json_str2 = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
        return json.loads(json_str2)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    lines = payload.splitlines(keepends=True)
    chunks: List[str] = []
    for line in lines:
        if not line.strip() and line:  # blank line (including just \n)
            chunks.append('ENTER')
            continue
        content = line.rstrip('\n')
        if not content and not line.endswith('\n'):
            continue
        for i in range(0, len(content), max_chunk):
            chunk = content[i:i + max_chunk]
            chunks.append(chunk)
            if i + max_chunk < len(content):
                chunks.append('ENTER')
        if line.endswith('\n') and content:
            chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and 'JSON' in str(last.get('error', '')):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns
    cmd = last.get('cmd', '')
    output = str(last.get('output', '')) + str(last.get('response', ''))
    if cmd == '' or (not output.strip() and proposed_finish.get('task_complete', False)) or 'Traceback' in output or 'Error:' in output:
        return False, "Zero commands or traceback detected"
    return True, ""