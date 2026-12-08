import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON object, handling markdown fences and prefix text; improved regex for inner quotes
    json_match = re.search(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```|(\{[\s\S]*?\})', text)
    if json_match:
        json_str = json_match.group(1) or json_match.group(2)
        # Clean escapes but preserve literal inner quotes and JSON structure
        json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    else:
        json_str = text
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: find balanced JSON-like braces (non-greedy, handles nested)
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
    # Split preserving semantics: use re.split but track exact trailing newline
    lines = re.split(r'([\r\n]+)', payload)
    chunks = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line:  # non-separator
            if len(line) > max_chunk:
                for j in range(0, len(line), max_chunk):
                    chunks.append(line[j:j + max_chunk])
            else:
                chunks.append(line)
        # Preserve separator only if not last (ENTER replaces final newline)
        elif i < len(lines) - 1 and chunks and not chunks[-1].endswith(('\n', '\r')):
            chunks.append(lines[i])
        i += 1
    # Add ENTER only for interactive (no trailing newline in original payload)
    ends_with_newline = payload.endswith(('\n', '\r'))
    if chunks and not ends_with_newline and chunks[-1] != 'ENTER':
        chunks.append('ENTER')
    # Filter any accidental empty strings from splitting
    return [c for c in chunks if c and c != '']

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands or tracebacks; allow after repeated rejections when task_complete."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    task_complete = proposed_finish.get('task_complete', False)
    consec_rejects = proposed_finish.get('consecutive_rejections', 0)
    # Block zero-command finishes (stricter: block unless task_complete AND enough rejections)
    if proposed_finish.get('tool') == 'finish' and not proposed_finish.get('commands'):
        if not (task_complete and consec_rejects >= 3):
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