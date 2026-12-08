import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove <think>...</think> blocks that may contain decoy JSON
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)
    # Extract first JSON-like object
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Strip trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Unescape inner quotes that are not already escaped properly
    json_str = re.sub(r'(?<!\\)\"', '\\"', json_str)
    # Remove any remaining control prefixes or markdown
    json_str = re.sub(r'^.*?(\{)', r'\1', json_str, flags=re.DOTALL)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: try to find and parse the innermost valid object
        inner = re.search(r'(\{[^{}]*\})', json_str)
        if inner:
            return json.loads(inner.group(1))
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C')
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    lines = payload.split('\n')
    chunks: List[str] = []
    for line in lines:
        if not line:
            if chunks and chunks[-1] != 'ENTER':
                chunks.append('ENTER')
            continue
        # Split long lines
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
            if i + max_chunk < len(line):
                chunks.append('ENTER')
    # Ensure final ENTER for trailing newline or non-empty payload
    if (payload.endswith('\n') or payload) and (not chunks or chunks[-1] not in ('ENTER', 'CTRL+C')):
        if chunks and chunks[-1] != 'CTRL+C':
            chunks.append('ENTER')
    # Normalize any remaining control chars to canonical form
    for i, c in enumerate(chunks):
        if c in ('^C', 'C-c', '\x03'):
            chunks[i] = 'CTRL+C'
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal hints, voice blocks, or missing deliverables."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and 'JSON' in str(last.get('error', '')):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns
    content = str(last.get('output', '')) + str(last.get('response', '')) + str(last.get('thought', ''))
    lower_content = content.lower()
    if not content.strip() or 'traceback' in lower_content or 'error:' in lower_content:
        return False, "Zero commands or traceback detected"
    # Suboptimal / feasible / bound rejection
    if any(kw in lower_content for kw in ('optim', 'bound', 'feasib', 'score')):
        return False, "Suboptimal solution detected"
    # Voice / caller speaking block
    if any(kw in lower_content for kw in ('voice', 'speaking', 'caller', 'talking')):
        return False, "Voice block while caller speaking"
    # Missing deliverable / registered file check
    if any(kw in lower_content for kw in ('result.json', 'deliverable', 'missing', 'register')) and 'file' in lower_content:
        return False, "Missing registered deliverable"
    # Check proposed_finish for explicit completion signals
    if proposed_finish and isinstance(proposed_finish, dict):
        if proposed_finish.get('done') is False:
            return False, "Explicitly not done"
    return True, ""