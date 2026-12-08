import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Handles leading <think>...</think> blocks, trailing commas, inner quotes."""
    text = raw_text.strip()
    # Remove leading think blocks
    text = re.sub(r'^\s*<think>.*?</think>\s*', '', text, flags=re.DOTALL)
    text = text.strip()
    if not text:
        return {}
    # Extract first JSON object (handles decoy braces before real JSON)
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if match:
        json_str = match.group(1)
        # Fix trailing comma before } or ]
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        # Fix unescaped inner double quotes by escaping them if inside string values
        # Simple heuristic: escape " that aren't already escaped and appear in values
        def escape_inner_quotes(m: re.Match) -> str:
            s = m.group(0)
            # If inside a string value, escape unescaped quotes
            if re.search(r':\s*"', s[:20]):  # rough heuristic for start of value
                return s.replace('"', '\\"')
            return s
        # Better: use a safer approach - replace obvious unescaped quotes in cmd etc.
        json_str = re.sub(r'(?<!\\)"(?![:}\],])', '\\"', json_str)  # simplistic
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            # Last resort: try original stripped text
            pass
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Final fallback for malformed: try to fix common issues
        fixed = re.sub(r',\s*([}\]])', r'\1', text)
        fixed = re.sub(r'"([^"]*?)"', lambda m: '"' + m.group(1).replace('"', '\\"') + '"', fixed)
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport.
    Splits long payloads, normalizes CTRL+C variants (^C, C-c, \r\n), respects max_chunk."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C')
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # Special handling for control characters
    if 'CTRL+C' in payload or '\x03' in payload:
        parts = []
        for p in re.split(r'(CTRL\+C|\x03)', payload):
            if p in ('CTRL+C', '\x03'):
                parts.append('CTRL+C')
                parts.append('ENTER')
            elif p.strip():
                parts.extend(chunk_transport(p.strip(), max_chunk))
        return parts
    # Split long payload into chunks
    if len(payload) <= max_chunk:
        return [payload]
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunk = payload[i:i + max_chunk]
        chunks.append(chunk)
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion.
    Rejects on error tracebacks, suboptimal notices, missing deliverables."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    # Check for error tracebacks in history
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn.get('output', ''))
            if 'Traceback' in out or 'KeyError' in out or 'Error' in out:
                return False, "error in history"
    task_complete = proposed_finish.get('task_complete', False)
    if not task_complete:
        return False, "not marked complete"
    # Check for suboptimal keywords
    notice = str(proposed_finish.get('notice', '')) + ' ' + str(proposed_finish.get('reason', ''))
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal', 'better']
    if any(kw.lower() in notice.lower() for kw in suboptimal_keywords):
        return False, "suboptimal completion"
    # Check consecutive rejections
    consec_rej = proposed_finish.get('consecutive_rejections', 0)
    if consec_rej > 0:
        return False, "has rejections"
    # Simple registered deliverable check (presence of output or file mention)
    has_deliverable = False
    for turn in turn_history:
        if isinstance(turn, dict):
            if turn.get('cmd') or turn.get('output') or 'file' in str(turn).lower():
                has_deliverable = True
                break
    if not has_deliverable:
        return False, "no deliverable"
    return True, ""