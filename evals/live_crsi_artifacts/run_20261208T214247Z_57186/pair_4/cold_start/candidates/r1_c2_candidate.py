import json
import re
from typing import Any, Dict, List, Tuple

def _extract_json(text: str) -> str:
    text = text.strip()
    if not text:
        return "{}"
    # Remove think blocks
    text = re.sub(r'<think>.*?</think>\s*', '', text, flags=re.DOTALL)
    # Find largest JSON-like object
    matches = re.findall(r'(\{.*\})', text, re.DOTALL)
    if not matches:
        return text
    candidate = max(matches, key=len)
    # Fix trailing commas
    candidate = re.sub(r',\s*(\s*[}\]])', r'\1', candidate)
    # Fix unescaped quotes in strings (naive but covers common cases)
    candidate = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', candidate)
    return candidate

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    cleaned = _extract_json(raw_text)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        # Fallback: try original stripped
        return json.loads(raw_text.strip())

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if 'CTRL+C' in payload:
        parts = re.split(r'(CTRL\+C)', payload)
        chunks = []
        for p in parts:
            if p == 'CTRL+C':
                chunks.append('CTRL+C')
            elif p.strip():
                for line in p.strip().split('\n'):
                    if line.strip():
                        chunks.extend([line.strip(), 'ENTER'])
        return chunks
    # Simple chunking for long payloads
    if len(payload) > max_chunk:
        return [payload[i:i+max_chunk] for i in range(0, len(payload), max_chunk)]
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice)."""
    if not proposed_finish.get("task_complete", False):
        return False, "not marked complete"
    # Check for error tracebacks in history
    for turn in turn_history:
        out = turn.get("output", "")
        if "Traceback" in out or "KeyError" in out or "Error" in out:
            return False, "error in history"
    # Check for suboptimal/feasible keywords
    notice = proposed_finish.get("notice", "") or ""
    lower_notice = notice.lower()
    bad_terms = ["optim", "bound", "feasib", "score", "suboptimal"]
    if any(term in lower_notice for term in bad_terms):
        return False, "suboptimal notice"
    # Check for registered deliverable (simple presence check)
    if not any(k in proposed_finish for k in ["deliverable", "output", "result", "file"]):
        return False, "missing deliverable"
    # Voice/call blocking heuristic (if caller speaking, block)
    if any("speak" in str(turn).lower() or "voice" in str(turn).lower() for turn in turn_history):
        if "caller" in str(turn_history).lower():
            return False, "voice block"
    return True, ""