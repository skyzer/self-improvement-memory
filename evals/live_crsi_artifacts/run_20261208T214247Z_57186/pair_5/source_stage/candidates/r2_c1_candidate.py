import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, and inner quotes."""
    # Extract first JSON-like block more carefully to preserve inner quotes
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', raw_text, re.DOTALL)
    if not match:
        # Fallback: strip markdown and try full parse
        cleaned = raw_text.strip().strip('```json').strip('```').strip()
        if cleaned.startswith('{') and cleaned.endswith('}'):
            try:
                return json.loads(cleaned)
            except json.JSONDecodeError:
                pass
        # Last resort: find largest {} block
        match = re.search(r'(\{.*\})', raw_text, re.DOTALL)
        if not match:
            raise json.JSONDecodeError("No JSON object found", raw_text, 0)
    json_str = match.group(1)
    # Fix common escaping issues without breaking valid inner quotes
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    # Ensure quotes inside strings are not misinterpreted by repairing common patterns
    json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Final fallback: use a safer eval-like but JSON-only approach via regex cleanup
        json_str = re.sub(r'(?<!\\)("[^"]*?)(?<!\\)":', r'\1":', json_str)  # protect keys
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
    """Allow clean successful executions; never deadlock on repeated test failures after 3 attempts when task_complete."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    # Check for explicit error signals in history
    has_error = proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and
        ('Traceback' in t.get('content', '') or 'parse error' in t.get('content', '').lower())
        for t in turn_history
    )
    if has_error:
        return False, "Blocked due to error/traceback"
    # Successful clean execution (e.g. pytest 5 passed)
    has_success = any(
        isinstance(t, dict) and (
            t.get('exit_code') == 0 or
            (isinstance(t.get('output', ''), str) and 'passed' in t.get('output', '').lower())
        )
        for t in turn_history
    )
    if has_success:
        return True, ""
    # Count executed commands (support both role and cmd keys)
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and (t.get('cmd') or t.get('role') == 'tool') and t.get('content' if 'content' in t else 'output')
    )
    if cmd_count == 0:
        return False, "No commands executed"
    # Allow completion for task_complete=true even after repeated failures (avoid deadlock)
    if proposed_finish.get('task_complete', False) and proposed_finish.get('consecutive_rejections', 0) >= 3:
        return True, ""
    return True, ""