import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks, markdown, and prefix text
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'```(?:json)?\s*', '', text, flags=re.IGNORECASE)
    text = re.sub(r'```\s*$', '', text, flags=re.IGNORECASE)
    # Extract first top-level JSON object with balanced braces (handles unescaped inner quotes)
    json_match = re.search(r'(\{(?:[^{}]|(?R))*\})', text)
    if json_match:
        json_str = json_match.group(1)
    else:
        json_str = text
    # Repair trailing commas and common JSON issues
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: attempt to repair inner quotes by escaping unescaped ones inside strings
        json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"', lambda m: ':' + json.dumps(m.group(1)), json_str)
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences and line endings
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    chunks = []
    i = 0
    while i < len(payload):
        # Detect control characters
        if payload[i:i+2] == 'C-' or payload[i:i+2] == '^C' or (i+1 < len(payload) and payload[i:i+2] == 'C-c'):
            chunks.append('CTRL+C')
            i += 2 if payload[i:i+2] in ('C-', '^C') else 3
            continue
        if payload[i] == '\n':
            if not chunks or chunks[-1] not in ('ENTER', 'CTRL+C'):
                chunks.append('ENTER')
            i += 1
            continue
        # Find next control or newline
        j = i
        while j < len(payload) and payload[j] not in ('\n', '^', 'C'):
            j += 1
        segment = payload[i:j].strip()
        if segment:
            if len(segment) > max_chunk:
                for k in range(0, len(segment), max_chunk):
                    chunks.append(segment[k:k + max_chunk])
            else:
                chunks.append(segment)
        i = j
    # Ensure final ENTER for commands not ending with newline
    if payload and not payload.endswith(('\n', '\r')) and chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
        chunks.append('ENTER')
    # Dedup trailing ENTERs
    while len(chunks) > 1 and chunks[-1] == 'ENTER' and chunks[-2] == 'ENTER':
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands or tracebacks; allow after repeated rejections when task_complete."""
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
    # Block suboptimal/voice/missing-deliverable notices; allow feasible suboptimal after rejections
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    block_keywords = ["optim", "bound", "feasib", "score", "voice", "speaking", "caller", "result.json", "deliverable", "file", "missing", "registered"]
    if any(kw in lower_notice for kw in block_keywords):
        if 'feasib' in lower_notice or 'optim' in lower_notice or 'score' in lower_notice:
            if consec_rejects >= 1 and task_complete:
                return True, ""
        return False, "suboptimal or missing deliverable"
    return True, ""