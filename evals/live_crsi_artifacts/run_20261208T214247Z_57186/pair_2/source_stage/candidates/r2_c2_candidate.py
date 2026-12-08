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
        # Clean ONLY literal backslashes before quotes (do not remove quotes); fix unescaped inner quotes
        json_str = re.sub(r'\\(["'']|/)', r'\1', json_str)
        json_str = re.sub(r'(?<!\\)\"', '"', json_str)
    else:
        json_str = text
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: find largest balanced JSON-like object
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
    # Split on newlines but do not keepends for clean chunking; handle long lines and ENTER
    lines = payload.splitlines(keepends=False)
    chunks = []
    for line in lines:
        if not line:
            chunks.append('ENTER')
            continue
        if len(line) > max_chunk:
            for i in range(0, len(line), max_chunk):
                chunks.append(line[i:i + max_chunk])
        else:
            chunks.append(line)
    # Add ENTER for interactive if last part had no terminating newline in original
    if payload.endswith('\n'):
        if chunks and chunks[-1] != 'ENTER':
            chunks.append('ENTER')
    elif chunks and not (chunks[-1].endswith('\n') or chunks[-1] == 'ENTER'):
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands or tracebacks; allow after 3 rejections to avoid deadlock."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    task_complete = bool(proposed_finish.get('task_complete', False))
    consec_rejects = proposed_finish.get('consecutive_rejections', 0)
    # Allow completion if task_complete and enough rejections (prevent deadlock)
    if task_complete and consec_rejects >= 3:
        return True, "task complete after rejections"
    # Check for error indicators in recent turns (more precise)
    for turn in reversed(turn_history[-5:]):
        if isinstance(turn, dict):
            content = turn.get('output', '') or turn.get('content', '') or str(turn)
            lower_content = content.lower()
            if 'traceback' in lower_content or 'parse error' in lower_content:
                return False, "error detected"
            if 'assertionerror' in lower_content and 'error' in lower_content:
                continue  # tolerate test failures
    # Block zero-command finishes
    if proposed_finish.get('tool') == 'finish' and not proposed_finish.get('commands'):
        return False, "zero commands"
    return True, ""