import json
import re
from typing import Any, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # First try to find JSON object with regex (handles fences, prefixes, think blocks)
    json_match = re.search(r'(?s)(?:```(?:json)?\s*)?(\{.*\})', text)
    if json_match:
        json_str = json_match.group(1)
    else:
        json_str = text
    # Use lenient decoder that tolerates trailing commas and some unescaped quotes
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(json_str)
        return obj
    except json.JSONDecodeError:
        # Fallback: try stripping common prefixes/suffixes and retry
        cleaned = re.sub(r'^.*?(\{.*\}).*?$', r'\1', json_str, flags=re.DOTALL)
        try:
            obj, _ = decoder.raw_decode(cleaned)
            return obj
        except json.JSONDecodeError:
            pass
    # Final balanced brace fallback
    brace_match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if brace_match:
        try:
            return json.loads(brace_match.group(1))
        except json.JSONDecodeError:
            pass
    raise json.JSONDecodeError('Failed to parse action', json_str, 0)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if not payload:
        return ['CTRL+C', 'ENTER'] if 'CTRL+C' in payload else []
    # Split on newlines, preserving control and command semantics
    lines = re.split(r'(\n)', payload)
    chunks = []
    for part in lines:
        if not part:
            continue
        if part == '\n':
            if chunks and chunks[-1] != 'ENTER':
                chunks.append('ENTER')
            continue
        if len(part) > max_chunk:
            for j in range(0, len(part), max_chunk):
                chunk = part[j:j + max_chunk]
                if chunk:
                    chunks.append(chunk)
        elif part.strip():
            chunks.append(part)
    # Add ENTER for non-terminated interactive commands
    if chunks and not payload.endswith(('\n', '\r')) and chunks[-1] != 'ENTER':
        chunks.append('ENTER')
    # Deduplicate trailing ENTERs
    while len(chunks) > 1 and chunks[-1] == 'ENTER' and chunks[-2] == 'ENTER':
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal rejects, voice conflicts, or missing deliverables."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    task_complete = proposed_finish.get('task_complete', False)
    consec_rejects = proposed_finish.get('consecutive_rejections', 0)
    tool = proposed_finish.get('tool')
    # Block zero-command finishes unless sufficient consecutive rejections
    if tool == 'finish' and not proposed_finish.get('commands'):
        if not (task_complete and consec_rejects >= 3):
            return False, "zero commands"
    # Scan recent history for blocking keywords
    notices = ["optim", "bound", "feasib", "score", "voice", "speaking", "caller", "result.json", "deliverable", "registered", "missing", "file"]
    for turn in reversed(turn_history[-5:]):
        if isinstance(turn, dict):
            content = turn.get('output', '') or turn.get('content', '') or str(turn)
            lower = content.lower()
            if 'traceback' in lower or 'parse error' in lower:
                return False, "error detected"
            if 'error' in lower and 'assertionerror' not in lower and consec_rejects < 3:
                return False, "error detected"
            for kw in notices:
                if kw in lower:
                    if any(term in lower for term in ["optim", "bound", "feasib", "score"]) and tool == 'finish':
                        return False, "suboptimal reject"
                    if any(term in lower for term in ["voice", "speaking", "caller"]) and tool == 'finish':
                        return False, "voice conflict"
                    if any(term in lower for term in ["result.json", "deliverable", "registered", "missing", "file"]) and tool == 'finish':
                        return False, "missing deliverable"
    return True, ""