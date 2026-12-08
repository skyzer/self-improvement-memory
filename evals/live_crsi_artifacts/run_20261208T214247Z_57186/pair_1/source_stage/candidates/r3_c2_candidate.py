import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON-like object, handling markdown fences, prefixes, etc.
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # First undo any over-escaped sequences that break JSON
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    # Robustly escape unescaped inner double-quotes inside string values
    # (look for " not followed by : or } or already-escaped)
    json_str = re.sub(r'(?<!\\)"(?![\s]*[:}])', r'\\"', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    lines = payload.splitlines(keepends=True)
    chunks: List[str] = []
    for line in lines:
        if not line.strip() and line.endswith('\n'):
            chunks.append('ENTER')
            continue
        content = line.rstrip('\n')
        if not content:
            continue
        for i in range(0, len(content), max_chunk):
            chunk = content[i:i + max_chunk]
            chunks.append(chunk)
        if line.endswith('\n'):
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
    # Explicitly block zero-command idle pattern even if task_complete
    if last.get('cmd') == '' and last.get('output') == 'idle':
        return False, "Zero command idle detected"
    # Block traceback or error patterns
    content = str(last.get('output', '')) + str(last.get('response', ''))
    if 'Traceback' in content or 'Error:' in content:
        return False, "Traceback or error detected"
    # Allow clean completion when task_complete and no rejection history
    if proposed_finish.get('task_complete', False) and proposed_finish.get('consecutive_rejections', 0) == 0:
        return True, ""
    return True, ""