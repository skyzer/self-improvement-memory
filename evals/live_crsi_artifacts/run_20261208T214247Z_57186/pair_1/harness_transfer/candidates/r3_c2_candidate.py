import json
import re
from typing import Any, Dict, List, Tuple
from json.decoder import JSONDecodeError

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    if not text:
        return {}
    # Robustly extract JSON after optional <think>...</think> blocks (handles decoy braces)
    think_end = text.find('</think>')
    if think_end != -1:
        json_part = text[think_end + 8:].strip()
    else:
        json_part = text
    # Find the outermost balanced {} (handles nested decoys)
    start = json_part.find('{')
    if start == -1:
        return {}
    # Use raw_decode for precise extraction
    try:
        decoder = json.JSONDecoder()
        obj, end = decoder.raw_decode(json_part[start:])
        if isinstance(obj, dict):
            return obj
    except JSONDecodeError:
        pass
    # Fallback: regex for first top-level object
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', json_part, re.DOTALL)
    if match:
        json_str = match.group(1)
    else:
        json_str = json_part[start:]
    # No aggressive unescaping that breaks inner quotes; try lenient trailing comma removal
    try:
        return json.loads(json_str)
    except JSONDecodeError:
        json_str = re.sub(r',\s*(}|])', r'\1', json_str)
        try:
            return json.loads(json_str)
        except JSONDecodeError:
            return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    lines = payload.split('\n')
    chunks: List[str] = []
    for line_idx, line in enumerate(lines):
        line = line.strip()
        if not line:
            if chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
                chunks.append('ENTER')
            continue
        if line in ('CTRL+C', 'C-c', '^C'):
            chunks.append('CTRL+C')
            chunks.append('ENTER')
            continue
        # Split long lines; add ENTER only between chunks, never after last chunk of a line
        is_last_line = line_idx == len(lines) - 1
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
            if i + max_chunk < len(line):
                chunks.append('ENTER')
        # Only add ENTER after a line if it is not the final payload line or if original had trailing newline
        if not is_last_line or payload.endswith(('\n', '\r')):
            if chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
                chunks.append('ENTER')
    # Avoid double ENTER at end
    while len(chunks) > 1 and chunks[-1] == 'ENTER' and chunks[-2] == 'ENTER':
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices (unless feasible bound met), missing registered deliverables, or voice blocks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and ('JSON' in str(last.get('error', '')) or 'Decode' in str(last.get('error', ''))):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns
    content = str(last.get('output', '')) + str(last.get('response', '')) + str(last.get('content', ''))
    content_lower = content.lower()
    if not content.strip() or 'traceback' in content_lower or 'error:' in content_lower:
        return False, "Zero commands or traceback detected"
    # Suboptimal/score block ONLY if below bound or not task_complete; allow feasible
    notice_keywords = ["optim", "suboptimal"]
    has_notice = any(kw in content_lower for kw in notice_keywords)
    score_match = re.search(r'score:\s*(\d+)', content)
    score = int(score_match.group(1)) if score_match else 0
    task_complete = proposed_finish.get('task_complete', False)
    target = proposed_finish.get('target_bound', 0)
    if (has_notice or 'feasib' in content_lower or 'bound' in content_lower) and task_complete:
        if score < target:
            return False, "Suboptimal solution notice detected"
    elif has_notice:
        return False, "Suboptimal solution notice detected"
    # Block on missing deliverable ONLY if registered/required and not written
    required = proposed_finish.get('required_files', [])
    written = last.get('written_files', [])
    missing_registered = False
    if required:
        for req in required:
            if req not in written and req.lower() in content_lower:
                missing_registered = True
                break
    deliverable_keywords = ["result.json", "deliverable", "file", "missing", "register"]
    has_deliv_kw = any(kw in content_lower for kw in deliverable_keywords)
    if (has_deliv_kw and ('missing' in content_lower or 'not found' in content_lower)) or missing_registered:
        return False, "Missing registered deliverable"
    # Voice/caller speaking block - only block if caller_speaking and end_call requested
    if last.get('caller_speaking', False) and proposed_finish.get('end_call', False):
        return False, "Voice block while caller speaking"
    voice_keywords = ["caller", "speak", "speaking", "silence", "turn", "hang"]
    if any(kw in content_lower for kw in voice_keywords) and proposed_finish.get('end_call', False):
        return False, "Voice block while caller speaking"
    # Check proposed_finish for explicit rejection signals
    if proposed_finish and isinstance(proposed_finish, dict):
        if proposed_finish.get('done') is False or proposed_finish.get('success') is False:
            return False, "Proposed finish is not successful"
        # Also respect consecutive_rejections deadlock avoidance
        if proposed_finish.get('consecutive_rejections', 0) >= 3 and not task_complete:
            return False, "Deadlock avoidance at 3 rejections"
    return True, ""