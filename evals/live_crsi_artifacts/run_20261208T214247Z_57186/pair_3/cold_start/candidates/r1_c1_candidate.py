import json
import re
from typing import Any, Dict, List, Tuple

def _clean_for_json(text: str) -> str:
    text = text.strip()
    # Remove leading <think>...</think> blocks (including nested braces)
    text = re.sub(r'^\s*<think>.*?</think>\s*', '', text, flags=re.DOTALL)
    # Remove trailing commas before } or ]
    text = re.sub(r',\s*([}\]])', r'\1', text)
    return text

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    cleaned = _clean_for_json(raw_text)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        # Fallback: extract first {} object with regex for robustness
        match = re.search(r'(\{.*\})', cleaned, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1))
            except json.JSONDecodeError:
                pass
        # Last resort: try to fix common quote issues
        fixed = re.sub(r':\s*"([^"]*?)"(?=\s*[,}])', r': "\1"', cleaned)
        return json.loads(fixed)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c|CTRL\+C|Control\+C', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # Split on newlines for terminal-like chunks
    lines = payload.split('\n')
    chunks = []
    for line in lines:
        if not line:
            continue
        if 'CTRL+C' in line:
            chunks.append('CTRL+C')
            # Keep remainder after control
            rest = line.split('CTRL+C', 1)[1].strip()
            if rest:
                chunks.append(rest)
            continue
        if len(line) > max_chunk:
            for i in range(0, len(line), max_chunk):
                chunks.append(line[i:i + max_chunk])
        else:
            chunks.append(line)
    # Add ENTER markers for line-based input
    result = []
    for c in chunks:
        result.append(c)
        if not c.startswith('CTRL+'):
            result.append('ENTER')
    return result

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice)."""
    if not proposed_finish.get("task_complete", False):
        return False, "not marked complete"
    # Reject on error tracebacks in history
    for turn in turn_history:
        out = turn.get("output", "")
        if "Traceback" in out or "KeyError" in out or "Error" in out:
            return False, "error in history"
    # Check for suboptimal/feasible keywords when rejecting
    notice = proposed_finish.get("notice", "")
    lower_notice = notice.lower()
    if any(k in lower_notice for k in ("optim", "bound", "feasib", "score")):
        return False, "suboptimal notice"
    # Require registered deliverable if task claims complete
    if not proposed_finish.get("deliverable_registered", False):
        return False, "missing deliverable"
    # Voice block while caller speaking (simple heuristic)
    if any("speaking" in turn.get("output", "").lower() for turn in turn_history):
        if proposed_finish.get("voice_active", False):
            return False, "voice conflict"
    return True, ""