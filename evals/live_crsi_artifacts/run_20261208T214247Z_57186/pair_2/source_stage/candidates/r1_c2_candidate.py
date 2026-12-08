import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output, handling fences, prefixes, and inner quotes."""
    text = raw_text.strip()
    # Extract content between ```json ... ``` or first {...} or [...] 
    fence_match = re.search(r'```(?:json)?\s*(.*?)\s*```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        # Find first JSON-like object or array
        obj_match = re.search(r'(\{.*\}|\[.*\])', text, re.DOTALL)
        if obj_match:
            candidate = obj_match.group(1)
        else:
            candidate = text
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Fallback: try stripping common prefixes/suffixes
        for prefix in ['Sure, running now:', 'Here is the action:', 'Action:']:
            if candidate.startswith(prefix):
                candidate = candidate[len(prefix):].strip()
                break
        return json.loads(candidate)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport: split lines, add ENTER, respect max_chunk."""
    if not payload:
        return []
    # Split on newlines, filter empty
    lines = [line for line in payload.split('\n') if line.strip() or line == '\n']
    chunks = []
    current = ''
    for line in lines:
        if line.endswith('\n') or line == '':
            to_add = line
        else:
            to_add = line + '\n'
        if len(current) + len(to_add) > max_chunk and current:
            chunks.append(current)
            current = to_add
        else:
            current += to_add
    if current:
        chunks.append(current)
    # For interactive, ensure trailing ENTER if not present (but keep exact for test)
    if payload.endswith('\n') and chunks and not chunks[-1].endswith('\n'):
        chunks[-1] += '\n'
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Block completion on parse errors, zero commands, or tracebacks in history."""
    for turn in turn_history:
        if turn.get('role') == 'assistant':
            content = turn.get('content', '')
            if 'Traceback' in content or 'Error:' in content:
                return False, "Blocking due to traceback/error in history"
            if 'parse error' in content.lower() or 'json decode' in content.lower():
                return False, "Blocking due to parse error"
        if turn.get('role') == 'tool' and turn.get('command_count', 0) == 0:
            return False, "Blocking zero commands"
    # Also check proposed
    if proposed_finish.get('status') == 'error' or proposed_finish.get('command_count', 0) == 0:
        return False, "Blocking proposed invalid finish"
    return True, ""