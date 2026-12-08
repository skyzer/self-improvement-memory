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
        # Fallback: try the extracted candidate (handles unescaped inner quotes better than raw text)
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
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks in tool outputs."""
    cmd_count = 0
    for turn in turn_history:
        if turn.get('role') == 'tool' or 'cmd' in turn:
            cmd_count += 1
            cmd = turn.get('cmd', '')
            output = turn.get('output', '')
            parse_err = turn.get('parse_error', False)
            if parse_err or cmd == '':
                return False, 'parse error or zero command'
            if isinstance(output, str) and ('Traceback' in output or 'Error:' in output):
                return False, 'traceback detected'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    if cmd_count == 0:
        return False, 'zero commands'
    return True, ''