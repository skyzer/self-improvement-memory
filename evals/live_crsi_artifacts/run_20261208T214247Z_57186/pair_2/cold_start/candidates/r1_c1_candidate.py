import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Tolerant to <think> blocks, trailing commas, unescaped inner quotes."""
    text = raw_text.strip()
    # Extract first JSON-like object, skipping leading non-JSON (e.g. <think>)
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        # fallback: try whole stripped text
        json_str = text
    else:
        json_str = match.group(1)
    # Remove trailing comma before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Fix common unescaped inner quotes in cmd strings (naive but effective for evolve cases)
    json_str = re.sub(r':\s*"([^"]*?)"([^"]*?)"', r': "\1\\"\2"', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport.
    Splits on common control sequences (CTRL+C, ^C, CRLF) and respects max_chunk."""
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
            if current:
                chunks.append(''.join(current))
                current = []
                current_len = 0
            chunks.append(part)
            continue
        # regular text chunking
        for i in range(0, len(part), max_chunk):
            sub = part[i:i+max_chunk]
            if current_len + len(sub) > max_chunk and current:
                chunks.append(''.join(current))
                current = []
                current_len = 0
            current.append(sub)
            current_len += len(sub)
    if current:
        chunks.append(''.join(current))
    # map back to expected tokens for evolve tests
    mapped = []
    for c in chunks:
        if c == 'CTRL+C':
            mapped.append('CTRL+C')
        elif c == 'ENTER':
            mapped.append('ENTER')
        elif c.strip() == '':
            continue
        else:
            mapped.append(c)
    return mapped

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion.
    Rejects on tracebacks, consecutive rejections, missing deliverables,
    or suboptimal notices (optim/bound/feasib/score/voice)."""
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    task_complete = proposed_finish.get('task_complete', False)
    # Reject if recent error traceback present
    for turn in turn_history[-3:]:
        out = turn.get('output', '')
        if 'Traceback' in out or 'KeyError' in out or 'Error' in out:
            return False, 'error_traceback'
    if consecutive_rejections > 0:
        return False, 'too_many_rejections'
    # Check for registered deliverable (simple heuristic: presence of file or result key)
    has_deliverable = any(
        any(k in str(turn).lower() for k in ('file', 'output', 'result', 'done'))
        for turn in turn_history
    )
    if task_complete and not has_deliverable:
        return False, 'missing_deliverable'
    # Reject suboptimal notices
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    if any(kw in lower_notice for kw in ('optim', 'bound', 'feasib', 'score', 'voice', 'speaking')):
        return False, 'suboptimal_notice'
    if task_complete:
        return True, 'task_complete'
    return True, ''