import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Non-greedy balanced brace match for first top-level JSON (avoids decoys in <think> etc.)
    match = re.search(r'(\{(?:[^{}]|(?R))*\})', text)
    if not match:
        match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('C-c', 'CTRL+C').replace('^C', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    lines = payload.split('\n')
    chunks: List[str] = []
    for line in lines:
        if not line:
            if chunks and chunks[-1] != 'ENTER':
                chunks.append('ENTER')
            continue
        # Split long lines without injecting ENTER between subchunks of same logical line
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
        # ENTER after each original line (including after final subchunk)
        chunks.append('ENTER')
    # Avoid trailing duplicate ENTER if payload did not end with newline
    if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices (unless meets bound), or missing deliverables."""
    if not turn_history:
        return True, ""
    has_error = False
    has_suboptimal_notice = False
    has_registered_deliverable = False
    score = None
    for turn in turn_history:
        if turn.get('error') or 'JSON' in str(turn.get('error', '')):
            has_error = True
        content = str(turn.get('output', '')) + str(turn.get('response', '')) + str(turn.get('notice', ''))
        lower = content.lower()
        if 'traceback' in lower or 'error:' in lower or (not content.strip() and turn.get('cmd') == ''):
            has_error = True
        if any(k in lower for k in ['optim', 'bound', 'feasib', 'suboptimal']):
            has_suboptimal_notice = True
        if any(k in lower for k in ['result.json', 'deliverable', 'registered', 'file produced', 'output file']):
            has_registered_deliverable = True
        # Extract score if present
        score_match = re.search(r'score[:\s]*(\d+)', content)
        if score_match:
            score = int(score_match.group(1))
    if has_error:
        return False, "Parse error or traceback in history"
    task_complete = proposed_finish.get('task_complete', False)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    target_bound = proposed_finish.get('target_bound', 0)
    meets_bound = score is not None and score >= target_bound
    if task_complete:
        if has_suboptimal_notice and not meets_bound and consecutive_rejections == 0:
            return False, "Suboptimal solution detected"
        if not has_registered_deliverable and not meets_bound:
            return False, "Missing registered deliverable"
        return True, ""
    if has_suboptimal_notice:
        return False, "Suboptimal solution detected"
    return True, ""