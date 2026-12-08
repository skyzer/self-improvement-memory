import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Robust to leading <think>...</think> blocks, trailing commas, unescaped inner quotes, and decoy braces."""
    text = raw_text.strip()
    # Remove leading <think>..</think> blocks (including nested or malformed)
    text = re.sub(r'^\s*<think>.*?</think>\s*', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Extract the first valid JSON object (handles extra text before/after)
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        # Fallback: try the whole stripped text
        json_str = text
    else:
        json_str = match.group(1)
    # Fix common JSON errors: trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Fix unescaped inner double-quotes by selectively escaping (naive but effective for common cases)
    # First, protect already-escaped, then escape lone " inside values
    json_str = re.sub(r'(?<!\\)"(?=(?:[^"\\]*\\.)*[^"]*$)', '\\"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: try original stripped text after basic cleanup
        cleaned = re.sub(r',\s*([}\]])', r'\1', text)
        return json.loads(cleaned)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport.
    Splits long payloads, normalizes CTRL+C variants (^C, C-c, \x03), handles CRLF, and respects max_chunk."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\x03', 'CTRL+C')
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # If payload contains explicit control markers, split into logical chunks
    if 'CTRL+C' in payload or 'ENTER' in payload:
        parts = []
        for line in re.split(r'(\n|CTRL\+C)', payload):
            if line == '\n':
                parts.append('ENTER')
            elif line == 'CTRL+C':
                parts.append('CTRL+C')
            elif line.strip():
                parts.append(line.strip())
        return parts
    # Regular chunking for long payloads
    if len(payload) <= max_chunk:
        return [payload]
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunk = payload[i:i + max_chunk]
        chunks.append(chunk)
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion based on history and proposal.
    Rejects on tracebacks, excessive rejections, suboptimal notices, or missing deliverables."""
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    task_complete = proposed_finish.get('task_complete', False)
    conversational_only = proposed_finish.get('conversational_only', False)
    target_bound = proposed_finish.get('target_bound', 0)
    required_files = proposed_finish.get('required_files', [])
    # Pure conversational only mode bypasses all checks
    if conversational_only:
        return True, ""
    # Check for error tracebacks in recent output
    for turn in turn_history[-3:]:
        output = turn.get('output', '') or ''
        if 'Traceback' in output or 'KeyError' in output or 'Error' in output:
            return False, 'error_traceback_detected'
    # Reject if too many consecutive rejections (deadlock prevention)
    if consecutive_rejections > 2:
        return False, 'excessive_rejections'
    # Suboptimal / feasible / bound / score rejection only applies when task_complete=True
    if task_complete:
        notice = proposed_finish.get('notice', '') or ''
        lower_notice = notice.lower()
        if any(kw in lower_notice for kw in ['optim', 'bound', 'feasib', 'score', 'suboptimal']):
            return False, 'suboptimal_notice'
    # Missing registered deliverable check
    if task_complete and required_files:
        delivered = False
        for turn in turn_history:
            written = turn.get('written_files', [])
            if isinstance(written, list):
                if any(req in str(written).lower() for req in required_files):
                    delivered = True
                    break
            out = turn.get('output', '') or ''
            if any(req.lower() in out.lower() for req in required_files):
                delivered = True
                break
        if not delivered:
            return False, 'missing_deliverable'
    return True, ""