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
        # Robust fallback: escape literal inner double-quotes that are not already escaped
        # (handles "hello world" inside cmd values without breaking JSON structure)
        def fix_quotes(m):
            inner = m.group(1)
            # Escape unescaped " inside the value
            fixed = re.sub(r'(?<!\\)\"', r'\\\"', inner)
            return '{"' + fixed + '"}'
        fixed_candidate = re.sub(r'\{"(.*?)"\}$', fix_quotes, candidate, flags=re.DOTALL)
        try:
            return json.loads(fixed_candidate)
        except json.JSONDecodeError:
            # Final safety: strip any remaining outer noise and try again
            clean = re.search(r'(\{.*\})', candidate, re.DOTALL)
            if clean:
                return json.loads(clean.group(1).strip())
            raise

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
        if turn.get('parse_error'):
            return False, 'parse error detected'
        if not turn.get('cmd') and turn.get('output') in ('idle', ''):
            return False, 'zero commands'
        if 'Traceback' in str(turn.get('output', '')) or 'Error:' in str(turn.get('output', '')):
            return False, 'traceback detected'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    cmd_count = len([c for c in turn_history if c.get('cmd')])
    if cmd_count == 0:
        return False, 'zero commands'
    return True, ''