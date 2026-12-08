import json
import re
from typing import Any

def _extract_json(text: str) -> str:
    text = text.strip()
    if not text:
        return '{}'
    # Remove leading <think>...</think> blocks
    text = re.sub(r'^\s*<think>.*?</think>\s*', '', text, flags=re.DOTALL)
    # Find the last well-formed JSON object
    json_match = re.search(r'(\{.*\})', text, re.DOTALL)
    if json_match:
        candidate = json_match.group(1)
        # Fix common trailing comma before } or ]
        candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
        return candidate
    # Fallback: try to find any { ... } pair
    brace_match = re.search(r'(\{[^}]*\})', text)
    if brace_match:
        candidate = brace_match.group(1)
        candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
        return candidate
    return '{}'

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    json_str = _extract_json(raw_text)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: try original stripped text
        return json.loads(raw_text.strip())

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    # Split on control characters and newlines for semantic chunks
    parts = re.split(r'(CTRL\+C|\^C)', payload)
    chunks = []
    current = ''
    for part in parts:
        if part in ('CTRL+C', '^C'):
            if current:
                chunks.append(current.strip())
                current = ''
            chunks.append('CTRL+C')
            continue
        if part.strip():
            current += part
            if len(current) >= max_chunk:
                chunks.append(current.strip())
                current = ''
    if current.strip():
        chunks.append(current.strip())
    # If no splits occurred, do length-based chunking
    if not chunks and len(payload) > max_chunk:
        for i in range(0, len(payload), max_chunk):
            chunk = payload[i:i + max_chunk]
            chunks.append(chunk)
    if not chunks:
        chunks = [payload]
    # Special handling for ENTER after controls
    result = []
    for c in chunks:
        result.append(c)
        if c in ('CTRL+C', '^C'):
            result.append('ENTER')
    return result

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice)."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish proposal"
    task_complete = proposed_finish.get("task_complete", False)
    if not task_complete:
        return False, "task not marked complete"
    consecutive_rejections = proposed_finish.get("consecutive_rejections", 0)
    if consecutive_rejections > 0:
        return False, "consecutive rejections"
    # Check history for errors or tracebacks
    for turn in turn_history[-5:]:
        if isinstance(turn, dict):
            output = turn.get("output", "") or ""
            exit_code = turn.get("exit_code")
            if "Traceback" in output or "KeyError" in output or "Error" in output:
                return False, "error in history"
            if exit_code is not None and exit_code != 0:
                return False, "nonzero exit code"
    # Check for suboptimal or feasibility notices
    notice = proposed_finish.get("notice", "") or ""
    lower_notice = notice.lower()
    bad_keywords = ["optim", "bound", "feasib", "score", "suboptimal"]
    if any(kw in lower_notice for kw in bad_keywords):
        return False, "suboptimal notice"
    # Check for registered deliverable
    if not proposed_finish.get("deliverable") and not any(
        t.get("cmd", "").startswith(("cat ", "write_file", "cp ")) for t in turn_history
    ):
        return False, "missing deliverable"
    # Voice/caller check (simple heuristic)
    if any("voice" in str(t).lower() or "speaking" in str(t).lower() for t in turn_history):
        if "caller" in str(turn_history).lower():
            return False, "voice block"
    return True, ""