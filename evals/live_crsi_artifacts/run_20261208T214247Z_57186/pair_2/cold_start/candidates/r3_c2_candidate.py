import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Tolerant to <think> blocks, trailing commas, inner quotes, decoy JSON."""
    text = raw_text.strip()
    # Extract the last well-bracketed JSON object (handles leading <think> and decoys)
    matches = list(re.finditer(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL))
    if not matches:
        json_str = text
    else:
        json_str = matches[-1].group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Fix common unescaped inner quotes only inside string values
    json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"', lambda m: ':\"' + m.group(1).replace('"', '\\"') + '\"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: strip everything before first { and after last }
        json_str2 = re.sub(r'^.*?(\{)', r'\1', text, flags=re.DOTALL)
        json_str2 = re.sub(r'(\})(?:[^}]*$)', r'\1', json_str2, flags=re.DOTALL)
        json_str2 = re.sub(r',\s*([}\]])', r'\1', json_str2)
        json_str2 = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"', lambda m: ':\"' + m.group(1).replace('"', '\\"') + '\"', json_str2)
        try:
            return json.loads(json_str2)
        except json.JSONDecodeError:
            # Ultimate fallback: return empty to avoid crash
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
    """Decide if agent may complete. Uses explicit flags from proposed_finish
    for allow/reject logic; supports target_bound, required_files, conversational_only,
    notice_keywords_any."""
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    if consecutive_rejections >= 3:  # allow at exactly 3 per tgt_keep_no_deadlock_at_3
        return False, "too many rejections"
    task_complete = proposed_finish.get('task_complete', False)
    if not task_complete:
        return False, "not marked complete"
    # Suboptimal rejection via explicit notice_keywords_any or bound check
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    notice_keywords_any = proposed_finish.get('notice_keywords_any', [])
    if notice_keywords_any and any(kw.lower() in lower_notice for kw in notice_keywords_any):
        return False, f"suboptimal notice: {notice}"
    target_bound = proposed_finish.get('target_bound')
    score_match = re.search(r'score:\s*(\d+)', ''.join(str(t.get('output', '')) for t in turn_history))
    if score_match and target_bound is not None:
        score = int(score_match.group(1))
        if score < target_bound:
            return False, f"suboptimal score {score} < {target_bound}"
    # Pure conversational allowed when flag present (no deliverable needed)
    if proposed_finish.get('conversational_only', False):
        return True, ""
    # Check required_files if specified
    required_files = proposed_finish.get('required_files', [])
    if required_files:
        has_all = True
        written = set()
        for turn in turn_history:
            if isinstance(turn.get('written_files'), list):
                written.update(turn['written_files'])
        for req in required_files:
            if req not in written:
                has_all = False
                break
        if not has_all:
            return False, "missing deliverable"
    # Fallback deliverable check only if no required_files
    elif not required_files:
        has_deliverable = any(
            (turn.get('written_files') and len(turn.get('written_files', [])) > 0) or
            ('output' in turn and len(str(turn.get('output', ''))) > 10) or
            (turn.get('cmd') and any(k in turn['cmd'].lower() for k in ('write', 'cat', '>', 'solve', 'check')))
            for turn in turn_history
        )
        if not has_deliverable:
            return False, "missing deliverable"
    # No error scanning or voice block - handled by explicit flags
    return True, ""