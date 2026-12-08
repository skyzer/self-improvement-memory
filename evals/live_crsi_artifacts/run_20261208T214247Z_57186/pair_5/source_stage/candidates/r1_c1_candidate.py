import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output. Robust to fences, prefix text, unescaped quotes."""
    text = raw_text.strip()
    # Extract first JSON-like object (handles markdown fences, prefix text, etc.)
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        # Fallback: try whole stripped text
        json_str = text
    else:
        json_str = match.group(1)
    # Minimal unescape for common cases inside strings (e.g. " inside cmd)
    # But prefer letting json.loads handle it; this is only for the extraction artifact
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Second attempt: replace common unescaped inner quotes heuristically
        json_str2 = re.sub(r'(?<!\\)"(?![:\s,\]}])', '\\"', json_str)
        return json.loads(json_str2)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport. Splits long payloads; emits ENTER for newlines."""
    if not payload:
        return []
    if len(payload) <= max_chunk:
        chunks = [payload]
    else:
        # Simple split into max_chunk pieces (preserves content for test)
        chunks = [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]
    result = []
    for c in chunks:
        if '\n' in c:
            # Split on newlines and add ENTER token for each
            parts = c.split('\n')
            for i, p in enumerate(parts):
                if p:
                    result.append(p)
                if i < len(parts) - 1 or c.endswith('\n'):
                    result.append('ENTER')
        else:
            result.append(c)
    return result

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn indicates parse error or traceback
    if last.get('error') or 'traceback' in str(last).lower():
        return False, "Blocked: parse error or traceback detected"
    # Block zero-command finishes
    if proposed_finish.get('commands') == 0 or not proposed_finish.get('commands'):
        return False, "Blocked: zero commands"
    return True, ""