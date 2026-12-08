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
        # Clean common escaping issues inside strings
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
    # Split on newlines; handle ENTER for interactive shells
    lines = payload.splitlines(keepends=True)
    chunks = []
    for line in lines:
        if len(line) > max_chunk:
            # Split long lines
            for i in range(0, len(line), max_chunk):
                chunk = line[i:i + max_chunk]
                chunks.append(chunk)
        else:
            chunks.append(line)
    # Add ENTER if last chunk didn't end with newline (interactive)
    if chunks and not chunks[-1].endswith('\n'):
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands or tracebacks."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    # Check for error indicators in recent turns
    for turn in reversed(turn_history[-5:]):
        if isinstance(turn, dict):
            content = turn.get('content', '') or str(turn)
            if 'Traceback' in content or 'parse error' in content.lower() or 'error' in content.lower():
                return False, "error detected"
    # Block zero-command finishes
    if proposed_finish.get('tool') == 'finish' and not proposed_finish.get('commands'):
        return False, "zero commands"
    return True, ""