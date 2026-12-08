import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON-like object, handling markdown fences, prefixes, etc.
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        # Fallback: try full text if no braces found
        json_str = text
    else:
        json_str = match.group(1)
    # Clean common escaping issues inside strings
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Split on newlines; emit ENTER for blank lines
    lines = payload.split('\n')
    chunks: List[str] = []
    for line in lines:
        if not line and chunks:  # empty line after content -> ENTER
            chunks.append('ENTER')
            continue
        if not line:
            continue
        # Split long lines into max_chunk pieces
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
            if i + max_chunk < len(line):
                chunks.append('ENTER')  # continue on next line
    # Final ENTER if payload ended with newline
    if payload.endswith('\n') and chunks and chunks[-1] != 'ENTER':
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and 'JSON' in str(last.get('error', '')):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns
    content = str(last.get('output', '')) + str(last.get('response', ''))
    if not content.strip() or 'Traceback' in content or 'Error:' in content:
        return False, "Zero commands or traceback detected"
    return True, ""