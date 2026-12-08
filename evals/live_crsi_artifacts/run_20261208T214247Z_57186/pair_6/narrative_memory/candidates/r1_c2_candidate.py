import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON-like object, handling fences, prefixes, think blocks, decoys
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        # Fallback: try whole stripped text
        json_str = text
    else:
        json_str = match.group(1)
    # Robustly fix trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Handle unescaped inner quotes in cmd/strings by properly escaping
    json_str = re.sub(r':\s*"([^"]*?)(?<!\\)"([^"]*?)"(?=\s*[:,}])', lambda m: ': ' + json.dumps(m.group(1) + '"' + m.group(2)), json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: find largest balanced {} via counter (handles nested)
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
        # Re-apply trailing comma fix and quote escaping
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        json_str = re.sub(r':\s*"([^"]*?)(?<!\\)"([^"]*?)"(?=\s*[:,}])', lambda m: ': ' + json.dumps(m.group(1) + '"' + m.group(2)), json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport; normalizes CTRL+C variants."""
    if not payload:
        return []
    # Normalize control signals to canonical form
    payload = re.sub(r'\^C|C-c|\x03', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload or 'CTRL+C' in payload:
        # Split on newlines, insert ENTER; treat CTRL+C as special
        parts = re.split(r'(\n|CTRL\+C)', payload)
        chunks = []
        for part in parts:
            if not part:
                continue
            if part == '\n':
                chunks.append('ENTER')
            elif part == 'CTRL+C':
                chunks.append('CTRL+C')
                chunks.append('ENTER')
            elif part.strip():
                chunks.append(part.strip())
        # Avoid duplicate trailing ENTER
        if chunks and chunks[-1] == 'ENTER' and not payload.endswith(('\n', 'CTRL+C')):
            if len(chunks) > 1 and chunks[-2] not in ('CTRL+C', 'ENTER'):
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
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, tracebacks, or specific notice keywords."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    full_text = json.dumps(turn_history, default=str).lower() + str(proposed_finish).lower()
    if last.get('error') or 'traceback' in full_text:
        return False, "Blocked due to error/traceback"
    cmds = [t for t in turn_history if t.get('tool') == 'bash' or 'cmd' in t or isinstance(t, dict) and 'cmd' in t]
    if len(cmds) == 0:
        return False, "Blocked: zero commands executed"
    # Simple parse error check via history flags
    if any('parse' in str(t).lower() and 'error' in str(t).lower() for t in turn_history):
        return False, "Blocked due to parse error"
    # Keyword-based rejection for suboptimal, missing deliverable, voice blocking
    block_patterns = {
        "optim": "suboptimal solution",
        "bound": "suboptimal solution",
        "feasib": "suboptimal solution",
        "score": "suboptimal solution",
        "result.json": "missing deliverable",
        "deliverable": "missing deliverable",
        "file": "missing deliverable",
        "missing": "missing deliverable",
        "caller": "voice block",
        "speak": "voice block",
        "silence": "voice block",
        "turn": "voice block",
        "hang": "voice block"
    }
    for kw, notice in block_patterns.items():
        if kw in full_text:
            return False, f"Blocked: {notice}"
    return True, ""