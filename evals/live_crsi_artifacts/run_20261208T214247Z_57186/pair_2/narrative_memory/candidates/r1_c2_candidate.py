import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON object, handling markdown fences, prefix text, think blocks, decoy braces
    json_match = re.search(r'(?s)(?:^|```(?:json)?\s*|\bthink\b.*?)(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text)
    if json_match:
        json_str = json_match.group(1)
        # Remove only outer escapes, preserve literal inner quotes and fix common JSON issues
        json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
        # Tolerate trailing commas (common in model output)
        json_str = re.sub(r',\s*(\}|\])', r'\1', json_str)
    else:
        json_str = text
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: stricter balanced brace extraction after cleaning
        brace_match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
        if brace_match:
            cleaned = brace_match.group(1)
            cleaned = re.sub(r',\s*(\}|\])', r'\1', cleaned)
            try:
                return json.loads(cleaned)
            except json.JSONDecodeError:
                pass
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport with control sequence normalization."""
    if not payload:
        return []
    # Normalize control sequences (C-c, ^C, Ctrl+C, CRLF) to canonical form
    payload = re.sub(r'(?i)(?:\^C|C-c|Ctrl\+?C|control\+?c)', 'CTRL+C', payload)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # Split on newlines while preserving them
    lines = re.split(r'(\n)', payload)
    chunks = []
    i = 0
    while i < len(lines):
        part = lines[i]
        if part == '\n':
            if chunks and chunks[-1] != 'ENTER':
                chunks.append('ENTER')
            i += 1
            continue
        if not part:
            i += 1
            continue
        if len(part) > max_chunk:
            for j in range(0, len(part), max_chunk):
                chunks.append(part[j:j + max_chunk])
        else:
            chunks.append(part)
        i += 1
    # Add ENTER for final non-newline-terminated interactive command
    if chunks and not payload.endswith('\n') and chunks[-1] != 'ENTER':
        chunks.append('ENTER')
    # Deduplicate trailing ENTERs
    while len(chunks) > 1 and chunks[-1] == 'ENTER' and chunks[-2] == 'ENTER':
        chunks.pop()
    # Map normalized CTRL+C
    for k in range(len(chunks)):
        if chunks[k] == 'CTRL+C':
            chunks[k] = 'CTRL+C'
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands or tracebacks; allow after repeated rejections when task_complete. Reject suboptimal or missing deliverable notices."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    task_complete = proposed_finish.get('task_complete', False)
    consec_rejects = proposed_finish.get('consecutive_rejections', 0)
    # Block zero-command finishes unless task_complete AND enough consecutive rejections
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
            # Block on suboptimal/feasible notices or missing deliverables
            notice_lower = lower
            if any(kw in notice_lower for kw in ['optim', 'bound', 'feasib', 'score', 'suboptimal']):
                return False, "suboptimal notice"
            if any(kw in notice_lower for kw in ['result.json', 'deliverable', 'file', 'missing', 'register']):
                return False, "missing deliverable"
    return True, ""