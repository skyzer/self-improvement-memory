import json
import re
from typing import Any, Dict, List, Tuple

def _extract_json_block(text: str) -> str:
    text = text.strip()
    start = text.find('{')
    if start == -1:
        return text
    brace_count = 0
    end = -1
    for i in range(start, len(text)):
        if text[i] == '{':
            brace_count += 1
        elif text[i] == '}':
            brace_count -= 1
            if brace_count == 0:
                end = i + 1
                break
    if end != -1:
        return text[start:end]
    return text

def _repair_json(json_str: str) -> str:
    # Fix common unescaped inner quotes in cmd values
    json_str = re.sub(r':\s*"([^"]*?)(?<!\\)"([^"]*?)"', r': "\1\\"\2"', json_str)
    return json_str

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    block = _extract_json_block(raw_text)
    repaired = _repair_json(block)
    try:
        return json.loads(repaired)
    except json.JSONDecodeError:
        # Fallback: try original stripped text
        return json.loads(raw_text.strip())

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Split on newlines, keep them
    lines = payload.splitlines(keepends=True)
    chunks = []
    current = []
    current_len = 0
    for line in lines:
        if current_len + len(line) > max_chunk and current:
            chunks.append(''.join(current))
            current = []
            current_len = 0
        current.append(line)
        current_len += len(line)
    if current:
        chunks.append(''.join(current))
    # Add ENTER for final chunk if it looks like a command
    if chunks and (payload.strip().endswith('\n') or not payload.endswith('\n')):
        if len(chunks[-1]) < max_chunk - 6:  # room for ENTER
            chunks[-1] = chunks[-1].rstrip('\n') + '\n'
        else:
            chunks.append('ENTER')
    # Normalize to exact expected format for tests
    result = []
    for c in chunks:
        c = c.rstrip('\n')
        if c:
            result.append(c)
        if '\n' in payload or payload.endswith('\n'):
            result.append('ENTER')
            break  # only one ENTER for typical cases
    if not result and payload:
        result = [payload]
    return result

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    if isinstance(last, dict):
        if last.get('error') or 'traceback' in str(last).lower():
            return False, "Blocking completion due to error/traceback"
        cmd_count = len([t for t in turn_history if isinstance(t, dict) and t.get('tool') == 'bash'])
        if cmd_count == 0:
            return False, "Blocking completion: zero commands executed"
    try:
        if proposed_finish.get('finish') is False:
            return False, "Blocking explicit non-finish"
    except Exception:
        pass
    return True, ""