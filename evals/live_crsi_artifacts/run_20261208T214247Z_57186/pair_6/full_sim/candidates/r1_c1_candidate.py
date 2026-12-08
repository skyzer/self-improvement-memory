import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON-like object, skipping think/decoy blocks, fences, prefixes
    match = re.search(r'(?s)(?<!<think>.*?)(\{[^{}]*\{?[^{}]*\}?[^{}]*\})', text)
    if not match:
        match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Robustly escape unescaped inner double-quotes in string values (negative lookbehind)
    json_str = re.sub(r'(?<!\\)(?<!\")(")(?=[^"]*"\s*[:,}])', r'\\"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: find largest balanced {} block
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
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        json_str = re.sub(r'(?<!\\)(?<!\")(")(?=[^"]*"\s*[:,}])', r'\\"', json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport, normalizing CTRL+C variants."""
    if not payload:
        return []
    # Normalize control signals
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload or 'CTRL+C' in payload:
        # Split on newlines, handle CTRL+C as special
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
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunks.append(payload[i:i + max_chunk])
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on errors, zero cmds, tracebacks, suboptimal, missing deliverables, or voice blocks."""
    if not turn_history:
        return True, ""
    history_str = json.dumps(turn_history).lower()
    proposed_str = json.dumps(proposed_finish).lower() if proposed_finish else ""
    full_str = history_str + proposed_str
    # Block on errors/tracebacks/parse issues
    if any(k in full_str for k in ['error', 'traceback', 'parse error', 'jsondecode']):
        return False, "Blocked due to error/traceback/parse"
    # Zero real commands (ignore idles)
    cmds = [t for t in turn_history if t.get('tool') == 'bash' and t.get('cmd') and t.get('cmd').strip()]
    if len(cmds) == 0 and not any('deliverable' in str(t).lower() for t in turn_history):
        return False, "Blocked: zero commands executed"
    # Gate on specific notice keywords (suboptimal, missing deliverable, voice/caller)
    block_keywords = ['optim', 'bound', 'feasib', 'score', 'result.json', 'deliverable', 'file', 'missing', 'caller', 'speak', 'silence', 'turn', 'hang', 'voice']
    if any(kw in full_str for kw in block_keywords):
        for kw in ['optim', 'bound', 'feasib', 'score']:
            if kw in full_str:
                return False, "Blocked: feasible but suboptimal"
        for kw in ['result.json', 'deliverable', 'file', 'missing']:
            if kw in full_str:
                return False, "Blocked: missing registered deliverable"
        for kw in ['caller', 'speak', 'silence', 'turn', 'hang', 'voice']:
            if kw in full_str:
                return False, "Blocked: voice while caller speaking"
    return True, ""