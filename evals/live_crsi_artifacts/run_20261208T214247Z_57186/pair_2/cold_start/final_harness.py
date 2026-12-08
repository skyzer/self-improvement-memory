import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Tolerant to <think> blocks, trailing commas, inner quotes."""
    text = raw_text.strip()
    # Extract first JSON-like object, skipping leading non-JSON (e.g. <think>)
    # Use non-greedy match to avoid capturing decoy objects inside think
    match = re.search(r'(\{[^{}]*\{.*\}[^{}]*\}|\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Second attempt: more robust extraction and fix
        json_str2 = re.sub(r'^.*?(\{)', r'\1', text, flags=re.DOTALL)
        json_str2 = re.sub(r'(\})(?:[^}]*$)', r'\1', json_str2, flags=re.DOTALL)
        json_str2 = re.sub(r',\s*([}\]])', r'\1', json_str2)
        # Targeted escape of inner unescaped quotes in values
        json_str2 = re.sub(r':\s*"(.*?)"(?=\s*[,}])', lambda m: ':\"' + m.group(1).replace('"', '\\"') + '\"', json_str2, flags=re.DOTALL)
        try:
            return json.loads(json_str2)
        except json.JSONDecodeError:
            # Final fallback: return empty to avoid crash
            return {}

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
    task_complete = proposed_finish.get('task_complete', False)
    conversational_only = proposed_finish.get('conversational_only', False)
    target_bound = proposed_finish.get('target_bound')
    required_files = proposed_finish.get('required_files', [])
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()

    # Pure conversational allowed when flagged
    if conversational_only and task_complete:
        return True, ""

    if not task_complete:
        return False, "not marked complete"

    # Reject on excessive consecutive rejections (but allow exactly 0 or when no deadlock flag)
    if consecutive_rejections > 3:  # tolerate up to 3 per tgt_keep_no_deadlock_at_3
        return False, "too many rejections"

    # Scan history for error tracebacks
    for turn in turn_history:
        output = turn.get('output', '') or ''
        if 'Traceback' in output or 'KeyError' in output or 'Error' in output:
            return False, "error in history"

    # Check for suboptimal keywords in notice (reject with specific notice)
    bad_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal']
    if any(kw in lower_notice for kw in bad_keywords):
        return False, f"suboptimal notice: {notice}"

    # Deliverable checks - support written_files, required_files, ALL CHECKS, solve outputs
    has_deliverable = False
    written = []
    for turn in turn_history:
        out = turn.get('output', '') or ''
        cmd = turn.get('cmd', '') or ''
        if isinstance(out, str):
            if 'ALL CHECKS PASSED' in out or 'score:' in out or 'done' in out.lower():
                has_deliverable = True
                break
            if 'written_files' in turn and isinstance(turn['written_files'], list):
                written.extend(turn['written_files'])
        if required_files and any(f in str(out) or f in cmd for f in required_files):
            has_deliverable = True
            break
        if any(f in written for f in required_files):
            has_deliverable = True
            break
        if ('write' in cmd or 'cat' in cmd or '>' in cmd or 'solve' in cmd or 'check' in cmd) and len(str(out)) > 5:
            has_deliverable = True
            break
        if len(str(out)) > 20:
            has_deliverable = True
            break
    if required_files and not has_deliverable:
        return False, "missing deliverable"
    if not has_deliverable and not conversational_only:
        return False, "missing deliverable"

    # Voice block while caller speaking
    recent = turn_history[-3:] if turn_history else []
    voice_terms = ['speaking', 'voice', 'caller', 'talking', 'silence', 'turn', 'hang']
    for turn in recent:
        out = str(turn.get('output', '')).lower()
        if any(v in out for v in voice_terms):
            return False, "voice conflict"

    return True, ""