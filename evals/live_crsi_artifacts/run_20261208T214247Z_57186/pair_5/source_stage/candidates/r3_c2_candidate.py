import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, and inner quotes."""
    # Extract first JSON-like block more robustly
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', raw_text, re.DOTALL)
    if not match:
        # Fallback: strip markdown and try full string
        cleaned = raw_text.strip().strip('```json').strip('```').strip()
        if cleaned.startswith('{') and cleaned.endswith('}'):
            try:
                return json.loads(cleaned)
            except json.JSONDecodeError:
                pass
        raise json.JSONDecodeError("No JSON object found", raw_text, 0)
    json_str = match.group(1)
    # Better handling for escaped inner quotes: remove only valid escapes, preserve literal quotes
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    # Fix common over-escaped patterns in cmd strings
    json_str = re.sub(r'\\\\"', r'\"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: try original cleaned
        cleaned = re.sub(r'\s+', ' ', json_str.strip())
        return json.loads(cleaned)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Split payload into chunks <= max_chunk; treat trailing newline as ENTER."""
    if not payload:
        return []
    chunks = []
    i = 0
    n = len(payload)
    while i < n:
        end = min(i + max_chunk, n)
        chunk = payload[i:end]
        if '\n' in chunk:
            # Split on newlines, replace final \n with ENTER if it ends the chunk
            parts = chunk.split('\n')
            for p in parts[:-1]:
                if p:
                    chunks.append(p)
                chunks.append('ENTER')
            if parts[-1]:
                chunks.append(parts[-1])
            elif end < n:
                chunks.append('ENTER')
        else:
            chunks.append(chunk)
        i = end
    # If original ended with newline and last chunk didn't add ENTER
    if payload.endswith('\n') and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Block completion on parse errors, zero commands, or tracebacks in history; allow clean executions and task_complete."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    task_complete = proposed_finish.get('task_complete', False)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    # Check for explicit error signals or tracebacks/parse errors in history
    has_error = proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and
        ('Traceback' in t.get('content', '') or 'parse error' in t.get('content', '').lower() or 'JSONDecodeError' in t.get('content', ''))
        for t in turn_history
    )
    if has_error and not task_complete:
        return False, "Blocked due to error/traceback"
    # Check recent history for clean pytest success (exit_code==0 or 'passed')
    has_clean_run = any(
        isinstance(t, dict) and t.get('cmd') == 'pytest' and
        (t.get('exit_code') == 0 or 'passed' in str(t.get('output', '')).lower())
        for t in turn_history[-5:]
    )
    if task_complete and (has_clean_run or consecutive_rejections < 4):
        return True, ""
    # Count non-empty tool commands
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and t.get('role') == 'tool' and t.get('content')
    )
    if cmd_count == 0 and not task_complete:
        return False, "No commands executed"
    if has_error:
        return False, "Blocked due to error/traceback"
    return True, ""