import json
import re
from typing import Any, Dict, List, Tuple

def _extract_json(text: str) -> str:
    text = text.strip()
    if not text:
        return '{}'
    # Remove <think>...</think> blocks (including nested-ish)
    text = re.sub(r'<think>.*?</think>\s*', '', text, flags=re.DOTALL)
    # Find largest JSON-like object
    obj_match = re.search(r'(\{.*\})', text, re.DOTALL)
    if obj_match:
        candidate = obj_match.group(1)
        # Fix common trailing comma before } or ]
        candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
        # Fix unescaped quotes inside string values (naive: escape inner doubles not preceded by \)
        candidate = re.sub(r'(?<!\\)"(?=[^"]*"\s*[:,}])', '\\"', candidate)
        return candidate
    return text

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    cleaned = _extract_json(raw_text)
    return json.loads(cleaned)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c|CTRL\+C|Control\+C', 'CTRL+C', payload, flags=re.IGNORECASE)
    # Split on control + newlines, preserving meaningful chunks
    parts = re.split(r'(CTRL\+C|\r?\n)', payload)
    chunks = []
    current = []
    for p in parts:
        if p in ('CTRL+C', '\n', '\r\n', '\r'):
            if current:
                chunks.append(''.join(current).strip() or p)
                current = []
            if p in ('\n', '\r\n', '\r'):
                chunks.append('ENTER')
            else:
                chunks.append('CTRL+C')
        else:
            current.append(p)
    if current:
        chunks.append(''.join(current).strip())
    # Enforce max_chunk size with splitting if needed
    result = []
    for c in chunks:
        if len(c) > max_chunk and c not in ('CTRL+C', 'ENTER'):
            for i in range(0, len(c), max_chunk):
                result.append(c[i:i+max_chunk])
        else:
            result.append(c)
    return result

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice)."""
    if not proposed_finish.get('task_complete', False):
        return False, 'not marked complete'
    # Check for error tracebacks in history
    for turn in turn_history:
        out = turn.get('output', '') or ''
        if 'Traceback' in out or 'KeyError' in out or 'Error' in out:
            return False, 'error in history'
    # Suboptimal / feasible rejection keywords
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    bad_terms = ['optim', 'bound', 'feasib', 'score', 'suboptimal']
    if any(t in lower_notice for t in bad_terms):
        return False, 'suboptimal notice'
    # Must have registered deliverable
    if not proposed_finish.get('deliverable') and not proposed_finish.get('registered_deliverable'):
        return False, 'missing deliverable'
    # Voice block while caller speaking (simple check)
    if proposed_finish.get('voice_active') and any('speaking' in (t.get('output') or '').lower() for t in turn_history):
        return False, 'voice conflict'
    return True, ''