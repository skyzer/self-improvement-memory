import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON-like object, handling markdown fences, prefixes, think blocks, etc.
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        # Fallback: try full text if no braces found
        json_str = text
    else:
        json_str = match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Clean common escaping issues inside strings (unescape quotes, etc.)
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    # Remove think blocks and other prefixes that may contain decoy JSON
    json_str = re.sub(r'<think>.*?</think>', '', json_str, flags=re.DOTALL | re.IGNORECASE)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # Split on newlines; emit ENTER for blank lines
    lines = payload.split('\n')
    chunks: List[str] = []
    for line in lines:
        if not line:
            if chunks and chunks[-1] != 'ENTER':
                chunks.append('ENTER')
            continue
        # Split long lines into max_chunk pieces
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
            if i + max_chunk < len(line):
                chunks.append('ENTER')
    # Ensure final ENTER if payload ended with newline or control seq
    if (payload.endswith(('\n', 'CTRL+C')) and chunks and chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    # Normalize any remaining control chars to canonical names
    normalized = []
    for c in chunks:
        if c.upper() in ('^C', 'C-C', 'CTRL+C', 'C-C\R'):
            normalized.append('CTRL+C')
        else:
            normalized.append(c)
    return normalized

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices, or missing deliverables."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and any(err in str(last.get('error', '')) for err in ('JSON', 'Decode', 'trailing comma')):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns
    content = str(last.get('output', '')) + str(last.get('response', '')) + str(last.get('notice', ''))
    lower_content = content.lower()
    if not content.strip() or 'traceback' in lower_content or 'error:' in lower_content:
        return False, "Zero commands or traceback detected"
    # Block suboptimal or infeasible notices
    notice = str(proposed_finish.get('notice', '')) + str(last.get('notice', ''))
    lower_notice = notice.lower()
    if any(kw in lower_notice for kw in ('optim', 'bound', 'feasib', 'suboptimal', 'score')):
        return False, "Suboptimal or infeasible solution detected"
    # Block if deliverable keywords suggest missing registered file
    if any(kw in lower_notice for kw in ('result.json', 'deliverable', 'file', 'missing', 'register')) and 'registered' not in lower_notice:
        return False, "Missing registered deliverable"
    return True, ""