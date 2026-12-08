import json
import re
from typing import Any, Dict, List, Tuple
from json.decoder import JSONDecodeError

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    if not text:
        return {}
    # First try to find JSON object with regex for prefixes like <think>...
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if match:
        json_str = match.group(1)
    else:
        json_str = text
    # Clean common escaping issues inside strings (unescape only standard escapes)
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    # Use lenient parsing: first attempt strict, then raw_decode for trailing data/commas
    try:
        return json.loads(json_str)
    except JSONDecodeError as e:
        if 'trailing comma' in str(e).lower() or 'extra data' in str(e).lower():
            try:
                decoder = json.JSONDecoder()
                obj, _ = decoder.raw_decode(json_str)
                if isinstance(obj, dict):
                    return obj
            except JSONDecodeError:
                pass
        # Final fallback: try stripping trailing commas manually
        json_str = re.sub(r',\s*(\}|\])', r'\1', json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    # Split on newlines; emit ENTER for blank lines or after controls
    lines = payload.split('\n')
    chunks: List[str] = []
    for line in lines:
        line = line.strip()
        if not line:
            if chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
                chunks.append('ENTER')
            continue
        if line in ('CTRL+C', 'C-c', '^C'):
            chunks.append('CTRL+C')
            chunks.append('ENTER')
            continue
        # Split long lines into max_chunk pieces without spurious ENTER on final piece
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
            if i + max_chunk < len(line):
                chunks.append('ENTER')
    # Ensure final ENTER if original ended with newline or control
    if (payload.endswith(('\n', '\r')) or 'CTRL+C' in payload) and chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices, or missing deliverables."""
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
    # Block on suboptimal/feasible/optimization notices
    notice_keywords = ["optim", "bound", "feasib", "score", "suboptimal"]
    if any(kw in content_lower for kw in notice_keywords):
        return False, "Suboptimal solution notice detected"
    # Block on missing deliverable patterns
    deliverable_keywords = ["result.json", "deliverable", "file", "missing", "register"]
    if any(kw in content_lower for kw in deliverable_keywords) and ('not found' in content_lower or 'missing' in content_lower):
        return False, "Missing registered deliverable"
    # Check proposed_finish for explicit rejection signals
    if proposed_finish and isinstance(proposed_finish, dict):
        if proposed_finish.get('done') is False or proposed_finish.get('success') is False:
            return False, "Proposed finish is not successful"
    return True, ""