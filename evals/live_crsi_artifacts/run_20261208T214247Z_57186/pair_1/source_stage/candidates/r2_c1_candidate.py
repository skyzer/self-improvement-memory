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
    # Robust cleanup for inner quotes: replace only truly unescaped " with \" while preserving valid escapes
    # First normalize common escapes, then fix unescaped quotes inside strings (heuristic)
    json_str = re.sub(r'(?<!\\)\"', r'\\"', json_str)
    json_str = re.sub(r'\\(["/bfnrt])', r'\\\1', json_str)  # protect already-escaped
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Final fallback: attempt to fix common prefix/suffix issues
        json_str = re.sub(r'^[^\{]*(\{.*\})[^}]*$', r'\1', json_str, flags=re.DOTALL)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Split on newlines; emit ENTER for blank lines
    lines = payload.split('\n')
    chunks: List[str] = []
    for line_idx, line in enumerate(lines):
        if not line:
            if line_idx > 0 or (line_idx == 0 and len(lines) > 1):
                chunks.append('ENTER')
            continue
        # Split long lines into max_chunk pieces WITHOUT inserting ENTER between sub-chunks
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
        # Only add ENTER after a full original line (including after last sub-chunk)
        if line_idx < len(lines) - 1 or payload.endswith('\n'):
            chunks.append('ENTER')
    # Avoid trailing duplicate ENTER
    while len(chunks) > 1 and chunks[-1] == 'ENTER' and chunks[-2] == 'ENTER':
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and 'JSON' in str(last.get('error', '')):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns (including explicit idle/empty cmd)
    cmd = last.get('cmd', '')
    output = str(last.get('output', '')) + str(last.get('response', ''))
    if (not cmd or not str(cmd).strip()) and ('idle' in output.lower() or not output.strip()):
        return False, "Zero commands or idle detected"
    if 'Traceback' in output or 'Error:' in output:
        return False, "Traceback or error detected"
    # Respect proposed_finish when task is marked complete and no consecutive rejections
    if proposed_finish.get('task_complete', False) and proposed_finish.get('consecutive_rejections', 0) == 0:
        return True, ""
    return True, ""