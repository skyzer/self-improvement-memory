import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON object, skipping think blocks/decoy braces (non-greedy)
    json_match = re.search(r'(?:<think>.*?</think>)?\s*(?:```(?:json)?\s*)?(\{.*\})(?:\s*```)?', text, re.DOTALL)
    if json_match:
        json_str = json_match.group(1)
        # Remove trailing commas (JSON5-like for trailing_comma case)
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        # Clean only control escapes, preserve literal inner quotes and backslashes
        json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    else:
        json_str = text
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: balanced braces after last { (handles decoy braces)
        brace_match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
        if brace_match:
            json_str2 = brace_match.group(1)
            json_str2 = re.sub(r',\s*([}\]])', r'\1', json_str2)
            json_str2 = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str2)
            try:
                return json.loads(json_str2)
            except json.JSONDecodeError:
                pass
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences early
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n')
    # Split preserving delimiters for precise control handling
    lines = re.split(r'([\n])', payload)
    chunks = []
    i = 0
    while i < len(lines):
        part = lines[i]
        if part in ('\n', '\r'):
            if chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
                chunks.append('ENTER')
            i += 1
            continue
        if not part or part.isspace():
            i += 1
            continue
        if 'CTRL+C' in part:
            chunks.append('CTRL+C')
            part = part.replace('CTRL+C', '').strip()
            if not part:
                i += 1
                continue
        if len(part) > max_chunk:
            for j in range(0, len(part), max_chunk):
                chunks.append(part[j:j + max_chunk])
        elif part:
            chunks.append(part)
        i += 1
    # Add ENTER for final non-terminated interactive command or after CTRL+C when original had newline
    if (chunks and chunks[-1] not in ('ENTER', 'CTRL+C') and
            (payload.endswith(('\n', '\r')) or 'CTRL+C' in payload)):
        chunks.append('ENTER')
    # Deduplicate trailing ENTERs
    while len(chunks) > 1 and chunks[-1] == 'ENTER' and chunks[-2] == 'ENTER':
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices or missing deliverables."""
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
    # Block on suboptimal notices, missing deliverables, or voice/caller speaking even if task_complete
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    notice_keywords_any = ['optim', 'bound', 'feasib', 'score', 'result.json', 'deliverable', 'file', 'missing', 'registered', 'caller', 'speak', 'silence', 'turn', 'hang', 'voice']
    if any(k in lower_notice for k in notice_keywords_any):
        return False, "suboptimal or missing deliverable or voice notice"
    # Also scan recent turn outputs for these keywords
    for turn in reversed(turn_history[-5:]):
        if isinstance(turn, dict):
            content = turn.get('output', '') or turn.get('content', '') or str(turn)
            lower = content.lower()
            if any(k in lower for k in notice_keywords_any):
                return False, "suboptimal or missing deliverable or voice notice"
    return True, ""