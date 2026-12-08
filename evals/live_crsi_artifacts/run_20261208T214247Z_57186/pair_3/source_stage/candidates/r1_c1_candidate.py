import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract JSON object: between ```json...``` or first { ... }
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        obj_match = re.search(r'(\{.*\})', text, re.DOTALL)
        candidate = obj_match.group(1).strip() if obj_match else text
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Fallback: try original stripped text
        return json.loads(text)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    if '\n' in payload or len(payload) > max_chunk:
        chunks = []
        for line in payload.splitlines(keepends=True):
            if len(line) > max_chunk:
                for i in range(0, len(line), max_chunk):
                    chunks.append(line[i:i + max_chunk])
            else:
                chunks.append(line)
        result = []
        for c in chunks:
            if c.endswith('\n'):
                result.append(c[:-1])
                result.append('ENTER')
            else:
                result.append(c)
        return result
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks."""
    for turn in turn_history:
        if turn.get('role') == 'assistant':
            content = turn.get('content', '')
            if 'Traceback' in content or 'Error:' in content:
                return False, 'traceback detected'
            if 'parse error' in content.lower() or 'jsondecodeerror' in content.lower():
                return False, 'parse error detected'
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, 'invalid finish'
    cmd_count = len([c for c in turn_history if c.get('role') == 'tool' or 'cmd' in str(c)])
    if cmd_count == 0:
        return False, 'zero commands'
    return True, ''