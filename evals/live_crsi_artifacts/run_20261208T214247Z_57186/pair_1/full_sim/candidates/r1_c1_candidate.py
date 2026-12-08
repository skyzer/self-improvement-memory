import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Non-greedy match for first top-level JSON object to avoid decoys in prefixes/think blocks
    match = re.search(r'(\{[^{}]*\})', text, re.DOTALL)
    if not match:
        match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Clean only invalid escapes, preserve valid JSON strings
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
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
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices, or missing deliverables."""
    if not turn_history:
        return True, ""
    notices = []
    has_error = False
    has_suboptimal = False
    has_deliverable = False
    for turn in turn_history:
        if turn.get('error') and 'JSON' in str(turn.get('error', '')):
            has_error = True
        content = str(turn.get('output', '')) + str(turn.get('response', '')) + str(turn.get('notice', ''))
        lower = content.lower()
        if 'traceback' in lower or 'error:' in lower or not content.strip():
            has_error = True
        if any(k in lower for k in ['optim', 'bound', 'feasib', 'score']):
            has_suboptimal = True
        if any(k in lower for k in ['result.json', 'deliverable', 'file', 'missing', 'registered']):
            has_deliverable = True
        if turn.get('notice'):
            notices.append(turn.get('notice'))
    if has_error:
        return False, "Parse error or traceback in history"
    if has_suboptimal and not proposed_finish.get('task_complete', False):
        return False, "Suboptimal solution detected"
    if not has_deliverable and proposed_finish.get('task_complete', False):
        return False, "Missing registered deliverable"
    return True, ""