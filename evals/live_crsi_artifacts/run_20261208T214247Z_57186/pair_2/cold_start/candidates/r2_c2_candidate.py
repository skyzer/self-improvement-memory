import json
import re
from typing import Any, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to prefixes, decoys, trailing commas."""
    text = raw_text.strip()
    if not text:
        return {}
    # Remove common <think>...</think> or similar prefix blocks
    text = re.sub(r'^<think>.*?</think>\s*', '', text, flags=re.DOTALL)
    text = re.sub(r'^\[.*?\]\s*', '', text, flags=re.DOTALL)
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(text)
        return obj
    except json.JSONDecodeError:
        # Fallback: extract first {} or [] via regex as last resort
        match = re.search(r'(\{.*\}|\[.*\])', text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1))
            except json.JSONDecodeError:
                pass
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport; splits long lines, normalizes ^C/C-c/CRLF into semantic chunks."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    # Split on newlines first
    lines = payload.split('\n')
    chunks = []
    for line in lines:
        if not line:
            continue
        if len(line) > max_chunk:
            # Split long line into max_chunk pieces (preserves as list of str)
            for i in range(0, len(line), max_chunk):
                chunks.append(line[i:i + max_chunk])
        else:
            chunks.append(line)
    # If original had explicit controls, ensure they appear as separate if needed
    if 'CTRL+C' in payload and 'CTRL+C' not in chunks:
        chunks.insert(0, 'CTRL+C')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide if proposed finish should be allowed; rejects on tracebacks, suboptimal language, missing deliverables, excessive rejections."""
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    task_complete = proposed_finish.get('task_complete', False)
    if not task_complete:
        return False, "task_complete flag not set"
    if consecutive_rejections > 2:
        return False, "too many consecutive rejections"
    # Scan history for error tracebacks that indicate failure
    for turn in turn_history:
        out = turn.get('output', '') or ''
        if 'Traceback' in out or 'KeyError' in out or 'Error' in out and turn.get('exit_code', 0) != 0:
            return False, "error traceback present"
    # Check for suboptimal/feasible notices that should reject
    notice = ''
    text = ' '.join(str(turn.get('output', '')) for turn in turn_history).lower()
    bad_keywords = ['optim', 'bound', 'feasib', 'suboptimal', 'score', 'better', 'improve']
    if any(kw in text for kw in bad_keywords):
        return False, "suboptimal notice detected"
    # Require a registered deliverable (simple heuristic: presence of file write or final output)
    has_deliverable = any('write_file' in str(turn.get('cmd', '')) or 'final' in str(turn.get('output', '')).lower() for turn in turn_history)
    if not has_deliverable:
        return False, "no registered deliverable found"
    return True, ""