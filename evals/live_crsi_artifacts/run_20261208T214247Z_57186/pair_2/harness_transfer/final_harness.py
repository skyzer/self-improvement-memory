import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks that may contain decoy JSON
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)
    # Extract first JSON object, handling markdown fences, prefix text, and trailing commas
    json_match = re.search(r'```(?:json)?\s*(\{.*\})\s*```|(\{.*\})', text, re.DOTALL)
    if json_match:
        json_str = json_match.group(1) or json_match.group(2)
        # Remove trailing commas before } or ]
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        # Preserve literal inner quotes by only unescaping known control sequences
        json_str = re.sub(r'\\([\\/bfnrt])', r'\1', json_str)
    else:
        json_str = text
        # Also clean trailing commas in raw text
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: find the last well-balanced JSON object with improved inner quote handling
        brace_matches = list(re.finditer(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL))
        for m in reversed(brace_matches):
            candidate = m.group(1)
            candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
            candidate = re.sub(r'\\([\\/bfnrt])', r'\1', candidate)
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n')
    # Split on newlines while preserving control and content
    parts = re.split(r'([\r\n]+)', payload)
    chunks = []
    for part in parts:
        if not part:
            continue
        if part in ('\n', '\r', '\r\n'):
            if chunks and chunks[-1] != 'ENTER':
                chunks.append('ENTER')
            continue
        # Handle control characters
        if 'CTRL+C' in part:
            chunks.append('CTRL+C')
            part = part.replace('CTRL+C', '')
            if not part.strip():
                continue
        if len(part) > max_chunk:
            for j in range(0, len(part), max_chunk):
                sub = part[j:j + max_chunk]
                if sub:
                    chunks.append(sub)
        elif part.strip():
            chunks.append(part)
    # Add ENTER for final non-newline-terminated command
    if chunks and not payload.endswith(('\n', '\r')) and chunks[-1] not in ('ENTER', 'CTRL+C'):
        chunks.append('ENTER')
    # Deduplicate trailing ENTERs
    while len(chunks) > 1 and chunks[-1] == 'ENTER' and chunks[-2] == 'ENTER':
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands or tracebacks; allow after repeated rejections when task_complete."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    task_complete = proposed_finish.get('task_complete', False)
    consec_rejects = proposed_finish.get('consecutive_rejections', 0)
    tool = proposed_finish.get('tool')
    # Block zero-command finishes unless task_complete AND enough consecutive rejections
    if tool == 'finish' and not proposed_finish.get('commands'):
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
    # Suboptimal gate: reject if certain keywords appear in notice (tighter list)
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    for kw in ['optim', 'bound', 'feasib', 'score']:
        if kw in lower_notice:
            return False, f"suboptimal: {kw}"
    # Missing deliverable gate (tighter list)
    for kw in ['result.json', 'deliverable', 'missing', 'register']:
        if kw in lower_notice:
            return False, f"missing deliverable: {kw}"
    # Voice block while caller speaking
    for turn in reversed(turn_history[-3:]):
        if isinstance(turn, dict) and turn.get('caller_speaking') and turn.get('cmd') in ('speak', 'voice'):
            return False, "caller speaking"
    return True, ""