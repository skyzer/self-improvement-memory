import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Robust extraction: skip <think>..</think>, markdown fences, and prefix text; find first real JSON object
    # Remove think blocks first to avoid decoy braces
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Find JSON object, preferring fenced or first top-level {}
    json_match = re.search(r'(?s)```(?:json)?\s*(\{.*?\})\s*```|(\{.*\})', text)
    if json_match:
        json_str = json_match.group(1) or json_match.group(2)
    else:
        json_str = text
    # Repair common JSON issues: trailing commas
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Robust fallback for unescaped inner quotes: extract via regex key-value pairs
        # This handles cases like "cmd": "grep "error" app.log"
        obj = {}
        # Match keys and values, handling nested quotes by capturing until last " before , or }
        for m in re.finditer(r'"([^"]+?)"\s*:\s*"((?:[^"]|"(?![,}]))*?)"', json_str):
            key = m.group(1)
            val = m.group(2)
            obj[key] = val
        # Also capture boolean fields
        for m in re.finditer(r'"([^"]+?)"\s*:\s*(true|false)', json_str, re.I):
            key = m.group(1)
            val = m.group(2).lower() == 'true'
            obj[key] = val
        if obj:
            return obj
        # Final fallback: balanced braces
        brace_match = re.search(r'(?s)(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text)
        if brace_match:
            json_str2 = brace_match.group(1)
            json_str2 = re.sub(r',\s*([}\]])', r'\1', json_str2)
            try:
                return json.loads(json_str2)
            except json.JSONDecodeError:
                pass
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences and line endings early
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    chunks = []
    # Tokenize: split on controls and newlines, preserving semantic ENTER/CTRL+C
    # Use re.split with capturing to keep delimiters
    tokens = re.split(r'(CTRL\+C|\^C|C-c|[\n]+)', payload)
    for token in tokens:
        if not token:
            continue
        if token in ('CTRL+C', '^C', 'C-c'):
            chunks.append('CTRL+C')
            continue
        if token in ('\n', '\r', '\r\n'):
            if chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
                chunks.append('ENTER')
            continue
        # For normal text (including long payloads), chunk if needed
        token = token.strip()
        if not token:
            continue
        if len(token) > max_chunk:
            for i in range(0, len(token), max_chunk):
                chunks.append(token[i:i + max_chunk])
        else:
            chunks.append(token)
    # Ensure final ENTER for non-terminated commands (unless ends with control)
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
    # Block suboptimal, voice, or missing deliverable notices using any-match keywords
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    block_keywords = ["optim", "bound", "feasib", "score", "voice", "speaking", "caller", "silence", "turn", "hang", "result.json", "deliverable", "file", "missing", "registered"]
    if any(kw in lower_notice for kw in block_keywords):
        return False, "suboptimal or missing deliverable"
    return True, ""