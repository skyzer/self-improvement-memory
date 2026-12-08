import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON object, handling markdown fences, prefix text, think blocks
    # More robust pattern that stops at last } and handles nested structures better
    json_match = re.search(r'(?s)(?:^|```(?:json)?\s*|\bthink\b.*?)(\{.*\})(?:\s*```|$)', text)
    if json_match:
        json_str = json_match.group(1)
        # Remove trailing commas before } or ]
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        # Unescape control sequences but keep literal quotes inside strings (handles unescaped quotes)
        json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
        # Remove think-block decoys by preferring last JSON object
        last_json_match = re.findall(r'(?s)\{.*\}', json_str)
        if last_json_match:
            json_str = last_json_match[-1]
    else:
        json_str = text
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: extract the last balanced {} object
        brace_matches = re.findall(r'(?s)(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text)
        for candidate in reversed(brace_matches):
            c = re.sub(r',\s*([}\]])', r'\1', candidate)
            try:
                return json.loads(c)
            except json.JSONDecodeError:
                continue
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences: C-c, ^C, Ctrl+C -> CTRL+C; handle CRLF
    payload = re.sub(r'(?i)(ctrl\+c|c-c|\^c)', 'CTRL+C', payload)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # Split on newlines but preserve control and command semantics
    parts = re.split(r'(\n)', payload)
    chunks = []
    for part in parts:
        if not part:
            continue
        if part == '\n':
            if chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
                chunks.append('ENTER')
            continue
        # Split long payload into max_chunk sizes
        if len(part) > max_chunk:
            for i in range(0, len(part), max_chunk):
                chunks.append(part[i:i + max_chunk])
        else:
            if part == 'CTRL+C':
                chunks.append('CTRL+C')
            else:
                chunks.append(part)
    # Ensure ENTER for final command unless already terminated or control
    if (chunks and not payload.endswith(('\n', '\r')) and 
            chunks[-1] not in ('ENTER', 'CTRL+C')):
        chunks.append('ENTER')
    # Deduplicate trailing ENTERs
    while len(chunks) > 1 and chunks[-1] == 'ENTER' and chunks[-2] == 'ENTER':
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands or tracebacks; allow after repeated rejections when task_complete. Also block suboptimal, voice, missing deliverables."""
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
    # New: block on suboptimal/feasible notices, voice blocks, missing registered deliverables
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    block_keywords = ['optim', 'bound', 'feasib', 'score', 'voice', 'speaking', 'caller', 'result.json', 'deliverable', 'file', 'missing', 'registered']
    if any(kw in lower_notice for kw in block_keywords):
        return False, "suboptimal or missing deliverable"
    return True, ""