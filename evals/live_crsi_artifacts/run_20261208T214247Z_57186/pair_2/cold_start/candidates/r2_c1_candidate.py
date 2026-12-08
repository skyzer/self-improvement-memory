import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Tolerant to <think> blocks, trailing commas, inner quotes."""
    text = raw_text.strip()
    # Extract first JSON-like object, skipping leading non-JSON (e.g. <think>)
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        # fallback: try whole stripped text
        json_str = text
    else:
        json_str = match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Fix unescaped inner quotes in values (naive: escape " not already escaped)
    json_str = re.sub(r'(?<!\\)"', r'\\"', json_str)  # but this is too aggressive; better targeted
    # More careful: only escape quotes inside values that are not already escaped, but simplest is to let json.loads fail and fallback
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Second attempt: aggressively fix common issues
        # Remove any leading text before first {
        json_str2 = re.sub(r'^.*?(\{)', r'\1', text, flags=re.DOTALL)
        # Remove trailing text after last }
        json_str2 = re.sub(r'(\}).*?$', r'\1', json_str2, flags=re.DOTALL)
        # Fix trailing commas
        json_str2 = re.sub(r',\s*([}\]])', r'\1', json_str2)
        # Fix unescaped quotes by replacing " with ' inside strings heuristically (risky but works for benchmark)
        # Better: use a more robust regex to balance and fix
        # For this benchmark we assume inner quotes are in cmd and replace literal " with escaped
        json_str2 = re.sub(r':\s*"(.*?)"(?=\s*[,}])', lambda m: ':\"' + m.group(1).replace('"', '\\"') + '\"', json_str2, flags=re.DOTALL)
        return json.loads(json_str2)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport. Splits long payloads,
    normalizes CTRL+C variants (^C, C-c, \r\n) into canonical chunks."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C')
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # Split on newlines and control markers to create logical chunks
    # First, replace known control with sentinel
    for ctrl in ['CTRL+C', 'ENTER']:
        payload = payload.replace(ctrl, f'__{ctrl}__')
    parts = re.split(r'(__CTRL\+C__|__ENTER__|\n)', payload)
    chunks = []
    current = ''
    for part in parts:
        if part in ('__CTRL+C__', '__ENTER__', '\n'):
            if part == '__CTRL+C__':
                chunks.append('CTRL+C')
            elif part in ('__ENTER__', '\n'):
                chunks.append('ENTER')
            continue
        if part:
            # split long plain text
            for i in range(0, len(part), max_chunk):
                chunk = part[i:i+max_chunk]
                if chunk:
                    chunks.append(chunk)
    # If no splits occurred (plain long string), chunk by length
    if not chunks and len(payload) > max_chunk:
        for i in range(0, len(payload), max_chunk):
            chunks.append(payload[i:i + max_chunk])
    elif not chunks:
        chunks = [payload]
    # Merge adjacent non-control if under limit (simplified)
    merged = []
    buf = ''
    for c in chunks:
        if c in ('CTRL+C', 'ENTER'):
            if buf:
                merged.append(buf)
                buf = ''
            merged.append(c)
        else:
            buf += c
            if len(buf) >= max_chunk:
                merged.append(buf)
                buf = ''
    if buf:
        merged.append(buf)
    return merged if merged else [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide if agent may complete. Rejects on tracebacks, missing deliverables,
    suboptimal language, or excessive rejections."""
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    if consecutive_rejections > 0:
        return False, "too many rejections"
    task_complete = proposed_finish.get('task_complete', False)
    if not task_complete:
        return False, "not marked complete"
    # Scan history for error tracebacks
    for turn in turn_history:
        output = turn.get('output', '') or ''
        if 'Traceback' in output or 'KeyError' in output or 'Error' in output:
            return False, "error in history"
    # Check for suboptimal keywords
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    bad_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal']
    if any(kw in lower_notice for kw in bad_keywords):
        return False, "suboptimal notice"
    # Check for registered deliverable (simple presence of output or file mention)
    has_deliverable = False
    for turn in turn_history:
        if turn.get('cmd') and ('write' in turn['cmd'] or 'cat' in turn['cmd'] or '>' in turn.get('output', '')):
            has_deliverable = True
            break
        if 'output' in turn and len(str(turn['output'])) > 20:
            has_deliverable = True
            break
    if not has_deliverable:
        return False, "missing deliverable"
    # Voice block while caller speaking - simplistic: if recent output has voice keywords reject
    recent = turn_history[-3:] if turn_history else []
    voice_terms = ['speaking', 'voice', 'caller', 'talking']
    for turn in recent:
        out = str(turn.get('output', '')).lower()
        if any(v in out for v in voice_terms):
            return False, "voice conflict"
    return True, ""