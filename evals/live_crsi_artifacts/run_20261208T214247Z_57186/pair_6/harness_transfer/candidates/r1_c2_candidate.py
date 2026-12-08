import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks and decoy JSON
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)
    # Extract first JSON-like object
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Clean trailing commas
    json_str = re.sub(r',\s*(\}|\])', r'\1', json_str)
    # Fix unescaped quotes in strings (common in cmd fields)
    json_str = re.sub(r':\s*"((?:[^"\\]|\\.)*?)"', lambda m: ': ' + json.dumps(m.group(1)), json_str)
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
        # Re-apply cleaning
        json_str = re.sub(r',\s*(\}|\])', r'\1', json_str)
        json_str = re.sub(r':\s*"((?:[^"\\]|\\.)*?)"', lambda m: ': ' + json.dumps(m.group(1)), json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload or 'CTRL+C' in payload:
        # Split on newlines and control, add ENTER
        parts = re.split(r'(\n|CTRL\+C)', payload)
        chunks = []
        for part in parts:
            if not part:
                continue
            if part == '\n':
                chunks.append('ENTER')
            elif part == 'CTRL+C':
                chunks.append('CTRL+C')
            elif part.strip():
                chunks.append(part.strip())
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunks.append(payload[i:i + max_chunk])
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, tracebacks, or specific notice keywords."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    if last.get('error') or 'traceback' in str(last).lower():
        return False, "Blocked due to error/traceback"
    cmds = [t for t in turn_history if t.get('tool') == 'bash' or 'cmd' in t]
    if len(cmds) == 0:
        return False, "Blocked: zero commands executed"
    # Simple parse error check via history flags
    if any('parse' in str(t).lower() and 'error' in str(t).lower() for t in turn_history):
        return False, "Blocked due to parse error"
    # Check proposed_finish for rejection keywords
    finish_text = str(proposed_finish).lower() + ' ' + str(turn_history[-5:]).lower()
    reject_patterns = {
        "optim": ["optim", "bound", "feasib", "score"],
        "deliverable": ["result.json", "deliverable", "file", "missing"],
        "voice": ["caller", "speak", "silence", "turn", "hang"]
    }
    for category, keywords in reject_patterns.items():
        if any(kw in finish_text for kw in keywords):
            return False, f"Blocked: {category} notice detected"
    return True, ""