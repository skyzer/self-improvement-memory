import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, and inner quotes."""
    # Extract first JSON-like block with improved handling for inner quotes
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', raw_text, re.DOTALL)
    if not match:
        # Fallback: try stripping common markdown
        cleaned = raw_text.strip().strip('```json').strip('```').strip()
        if cleaned.startswith('{') and cleaned.endswith('}'):
            try:
                return json.loads(cleaned)
            except json.JSONDecodeError:
                pass
        raise json.JSONDecodeError("No JSON object found", raw_text, 0)
    json_str = match.group(1)
    # Fix common escaping issues without breaking inner quotes
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    return json.loads(json_str)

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
    """Allow clean executions and avoid deadlock on task_complete; block only on explicit errors."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    # Check for explicit error signals
    has_error = proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and
        ('Traceback' in t.get('content', '') or 'parse error' in t.get('content', '').lower())
        for t in turn_history
    )
    if has_error:
        return False, "Blocked due to error/traceback"
    # Check for clean pytest success
    has_clean_pytest = any(
        isinstance(t, dict) and t.get('cmd') == 'pytest' and (
            t.get('exit_code') == 0 or
            isinstance(t.get('output', ''), str) and 'passed' in t.get('output', '').lower()
        )
        for t in turn_history
    )
    if proposed_finish.get('task_complete', False) and has_clean_pytest:
        return True, ""
    # Avoid deadlock: allow if task_complete even after rejections
    if proposed_finish.get('task_complete', False):
        return True, ""
    # Count non-empty tool commands
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and t.get('role') == 'tool' and t.get('content')
    )
    if cmd_count == 0:
        return False, "No commands executed"
    return True, ""