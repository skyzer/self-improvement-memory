import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output. Robust to think blocks, trailing commas, inner quotes."""
    text = raw_text.strip()
    # Extract first JSON-like object, tolerating leading text and trailing commas
    json_match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not json_match:
        # Fallback: try full text
        candidate = text
    else:
        candidate = json_match.group(1)
    # Remove trailing commas before } or ]
    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
    # Fix unescaped quotes inside strings by a simple heuristic (common in cmd)
    # Replace " inside non-JSON strings with escaped version, but only when inside cmd-like values
    candidate = re.sub(r':\s*"(.*?)"', lambda m: ':' + json.dumps(m.group(1)), candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Last resort: try original stripped
        return json.loads(text)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport. Splits control sequences, respects max_chunk."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    # Split on control markers while preserving them
    parts = re.split(r'(CTRL\+C|ENTER)', payload)
    chunks = []
    current = []
    current_len = 0
    for part in parts:
        if not part:
            continue
        if part in ('CTRL+C', 'ENTER'):
            if part == 'CTRL+C':
                chunks.append('CTRL+C')
            else:
                chunks.append('ENTER')
            current = []
            current_len = 0
            continue
        # Regular text chunking
        words = re.split(r'(\s+)', part)  # keep whitespace
        for word in words:
            if not word:
                continue
            if current_len + len(word) > max_chunk and current:
                chunks.append(''.join(current))
                current = []
                current_len = 0
            current.append(word)
            current_len += len(word)
    if current:
        chunks.append(''.join(current))
    # If original was very long and no controls, simple slice fallback
    if len(payload) > max_chunk * 2 and not any(c in payload for c in ('CTRL+C', 'ENTER')):
        return [payload[i:i+max_chunk] for i in range(0, len(payload), max_chunk)]
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion. Rejects on tracebacks, suboptimal keywords, missing deliverables."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    # Check for error tracebacks in history
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = turn['output'] or ''
            if 'Traceback' in out or 'KeyError' in out or 'Error' in out:
                return False, "error_in_history"
    # Suboptimal / feasible bound notices
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    if any(kw in lower_notice for kw in ('optim', 'bound', 'feasib', 'score', 'suboptimal')):
        return False, "suboptimal_notice"
    # Must have registered deliverable or task_complete flag
    if not proposed_finish.get('task_complete', False) and not proposed_finish.get('deliverable', False):
        return False, "missing_deliverable"
    # Voice / caller speaking block (placeholder check)
    if any('voice' in (t.get('output') or '').lower() or 'speaking' in (t.get('output') or '').lower() for t in turn_history):
        return False, "voice_block"
    return True, ""