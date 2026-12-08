import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks that may contain decoy JSON
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)
    # Extract first JSON object more safely for inner quotes: prefer code fences then balanced outer braces
    json_match = re.search(r'```(?:json)?\s*(\{.*?(?<!\\\\)\".*?(?<!\\\\)\".*?\})\s*```|(\{.*?(?<!\\\\)\".*?(?<!\\\\)\".*?\})', text, re.DOTALL)
    if not json_match:
        json_match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if json_match:
        json_str = json_match.group(1) or json_match.group(2) or json_match.group(0)
        # Clean trailing commas
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        # Do not unescape inner quotes; only fix known safe escapes if needed
    else:
        json_str = text
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: find last balanced JSON, preserve original quotes
        brace_matches = list(re.finditer(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL))
        for m in reversed(brace_matches):
            candidate = m.group(1)
            candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
        # Last resort: try to fix common quote escaping by treating as raw
        try:
            fixed = re.sub(r'(?<!\\)\"', '\\"', json_str)
            return json.loads(fixed)
        except json.JSONDecodeError:
            raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n')
    chunks = []
    # Split into lines, but handle long lines by chunking without losing content
    lines = payload.splitlines(keepends=True)
    for line in lines:
        if not line.strip() and line in ('\n', '\r', '\r\n'):
            if chunks and chunks[-1] != 'ENTER':
                chunks.append('ENTER')
            continue
        # Handle control characters
        ctrl_part = line
        if 'CTRL+C' in ctrl_part or '^C' in ctrl_part:
            chunks.append('CTRL+C')
            ctrl_part = ctrl_part.replace('CTRL+C', '').replace('^C', '')
            if not ctrl_part.strip():
                continue
            line = ctrl_part
        if len(line) > max_chunk:
            for i in range(0, len(line), max_chunk):
                sub = line[i:i + max_chunk]
                if sub:
                    chunks.append(sub)
            # After long chunk, add ENTER only if original line ended with newline
            if line.endswith(('\n', '\r')) and chunks and chunks[-1] != 'ENTER':
                chunks.append('ENTER')
        elif line.strip():
            chunks.append(line.rstrip('\n\r'))
            if line.endswith(('\n', '\r')):
                chunks.append('ENTER')
    # Add ENTER for final non-newline-terminated payload
    if payload and not payload.endswith(('\n', '\r')) and chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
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
    # Suboptimal gate: reject only if notice contains suboptimal keywords (do not reject feasible good scores)
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    suboptimal_kws = ['optim', 'bound', 'feasib', 'score']
    if any(kw in lower_notice for kw in suboptimal_kws) and not task_complete:
        for kw in suboptimal_kws:
            if kw in lower_notice:
                return False, f"suboptimal: {kw}"
    # Missing deliverable gate: reject only on explicit missing deliverable notices
    deliverable_kws = ['result.json', 'deliverable', 'missing', 'register']
    if any(kw in lower_notice for kw in deliverable_kws) and 'written_files' not in str(turn_history):
        for kw in deliverable_kws:
            if kw in lower_notice:
                return False, f"missing deliverable: {kw}"
    # Voice block while caller speaking
    for turn in reversed(turn_history[-3:]):
        if isinstance(turn, dict) and turn.get('caller_speaking') and turn.get('cmd') in ('speak', 'voice'):
            return False, "caller speaking"
    return True, ""