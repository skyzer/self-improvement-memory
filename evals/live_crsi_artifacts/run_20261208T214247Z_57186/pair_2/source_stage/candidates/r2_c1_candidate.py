import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON object, handling markdown fences and prefix text
    json_match = re.search(r'```(?:json)?\s*(\{.*\})\s*```|(\{.*\})', text, re.DOTALL)
    if json_match:
        json_str = json_match.group(1) or json_match.group(2)
        # Clean ONLY outer escapes; preserve literal " inside JSON strings (fix for unescaped_quotes)
        json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    else:
        json_str = text
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: try to find and parse balanced braces
        brace_match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
        if brace_match:
            try:
                return json.loads(brace_match.group(1))
            except json.JSONDecodeError:
                pass
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize: split on newlines but treat payload as literal; avoid keepends distortion
    if '\n' in payload or '\r' in payload:
        lines = re.split(r'[\r\n]+', payload)
        # Re-add trailing newline flag
        ends_with_newline = payload.endswith(('\n', '\r'))
    else:
        lines = [payload]
        ends_with_newline = False
    chunks = []
    for line in lines:
        if not line and not ends_with_newline:
            continue
        if len(line) > max_chunk:
            for i in range(0, len(line), max_chunk):
                chunk = line[i:i + max_chunk]
                chunks.append(chunk)
        else:
            chunks.append(line)
    # Add ENTER only if last chunk did not end with newline (interactive shell)
    if chunks and not ends_with_newline:
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands or tracebacks; allow after repeated rejections when task_complete."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    task_complete = proposed_finish.get('task_complete', False)
    consec_rejects = proposed_finish.get('consecutive_rejections', 0)
    # Block zero-command finishes (but allow if task_complete after rejections)
    if proposed_finish.get('tool') == 'finish' and not proposed_finish.get('commands'):
        if not task_complete or consec_rejects < 3:
            return False, "zero commands"
    # Check for error indicators in recent turns (avoid false positive on test AssertionError)
    for turn in reversed(turn_history[-5:]):
        if isinstance(turn, dict):
            content = turn.get('output', '') or turn.get('content', '') or str(turn)
            lower = content.lower()
            if 'traceback' in lower or 'parse error' in lower:
                return False, "error detected"
            if 'error' in lower and 'assertionerror' not in lower and consec_rejects < 3:
                return False, "error detected"
    return True, ""