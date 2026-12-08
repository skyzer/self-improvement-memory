import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON-like object, handling fences, prefixes, etc.
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        # Fallback: try whole stripped text
        json_str = text
    else:
        json_str = match.group(1)
    # Robustly escape unescaped inner quotes inside string values only
    # First pass: escape quotes not preceded by backslash or at start of value
    def escape_inner_quotes(m):
        key = m.group(1)
        val = m.group(2)
        # Escape unescaped " inside the value
        val_escaped = re.sub(r'(?<!\\)("(?![,}]))', r'\\1', val)
        return f': "{val_escaped}"'
    json_str = re.sub(r'("cmd"\s*:\s*)"((?:[^"\\]|\\.)*?)"(?=\s*[,}])', escape_inner_quotes, json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: find largest balanced {} 
        start = text.find('{')
        if start == -1:
            raise
        count = 0
        end = start
        for i, c in enumerate(text[start:], start):
            if c == '{':
                count += 1
            elif c == '}':
                count -= 1
                if count == 0:
                    end = i + 1
                    break
        json_str = text[start:end]
        # Re-apply escaping on balanced block
        json_str = re.sub(r'("cmd"\s*:\s*)"((?:[^"\\]|\\.)*?)"(?=\s*[,}])', escape_inner_quotes, json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    if '\n' in payload:
        # Split on newlines, add ENTER for each
        lines = payload.rstrip('\n').split('\n')
        chunks = []
        for line in lines:
            if line:
                chunks.append(line)
            chunks.append('ENTER')
        if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunks.append(payload[i:i + max_chunk])
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    if last.get('error') or 'traceback' in str(last).lower():
        return False, "Blocked due to error/traceback"
    # Count only non-idle/non-empty commands
    cmds = [t for t in turn_history if t.get('cmd') and t.get('cmd').strip() and (t.get('tool') == 'bash' or 'cmd' in t)]
    if len(cmds) == 0:
        return False, "Blocked: zero commands executed"
    # Simple parse error check via history flags
    if any('parse' in str(t).lower() and 'error' in str(t).lower() for t in turn_history):
        return False, "Blocked due to parse error"
    return True, ""