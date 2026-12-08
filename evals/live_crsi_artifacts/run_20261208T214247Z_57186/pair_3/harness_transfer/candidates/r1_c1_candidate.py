import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove <think>...</think> blocks
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Extract JSON: between ```json...``` or first { ... }
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        obj_match = re.search(r'(\{.*\})', text, re.DOTALL)
        candidate = obj_match.group(1).strip() if obj_match else text
    # Robustify: remove trailing commas before } or ]
    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
    # Unescape inner quotes that are not properly escaped for JSON
    candidate = re.sub(r'(?<!\\)("[^"]*?"(?=\s*[:,}]))', lambda m: m.group(1).replace('"', '\\"'), candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Last resort: try original stripped text
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # If still fails, try cleaning text too
            cleaned = re.sub(r',\s*([}\]])', r'\1', text)
            return json.loads(cleaned)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport. Normalizes CTRL+C variants."""
    if not payload:
        return []
    # Normalize control characters to canonical form
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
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
            c = c.rstrip('\n\r')
            if c == 'CTRL+C':
                result.append('CTRL+C')
                result.append('ENTER')
                continue
            if c:
                result.append(c)
            if c or True:  # every original line ends with ENTER
                result.append('ENTER')
        # dedup trailing ENTER if any
        if result and result[-1] == 'ENTER' and len(result) > 1:
            pass  # keep as-is per spec
        return result
    # single chunk case
    if payload.strip() in ('^C', 'C-c', 'CTRL+C'):
        return ['CTRL+C', 'ENTER']
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks. Allows conversational replies and checks for suboptimal notices."""
    has_cmd = False
    for turn in turn_history:
        if turn.get('parse_error'):
            return False, 'parse error detected'
        if turn.get('cmd'):
            has_cmd = True
        output = str(turn.get('output', ''))
        if 'Traceback' in output or 'Error:' in output:
            return False, 'traceback detected'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    if not has_cmd:
        # allow pure conversational if finish claims complete
        if proposed_finish.get('task_complete'):
            return True, ''
        return False, 'zero commands'
    # Check for suboptimal notice keywords in any output
    notice_keywords = ["optim", "bound", "feasib", "score", "result.json", "deliverable", "file", "missing"]
    for turn in turn_history:
        output = str(turn.get('output', '')).lower()
        if any(k in output for k in notice_keywords):
            return False, 'suboptimal notice detected'
    return True, ''