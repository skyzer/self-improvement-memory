import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON object, handling markdown fences, prefix text, think blocks, decoy braces
    json_match = re.search(r'(?s)(?:^|```(?:json)?\s*|\bthink\b.*?(?=\{)|.*?)((\{.*?(?<=\})\s*(?:```)?))(?=\s*(?:```|$))', text)
    if json_match:
        json_str = json_match.group(1)
    else:
        json_str = text
    # Clean: remove trailing commas, remove only outer escapes (preserve inner literal quotes), handle ctrl chars
    json_str = re.sub(r',\s*(?=\}|\])', '', json_str)
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    json_str = re.sub(r'[\x00-\x1F\x7F]', '', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: find first balanced JSON object ignoring decoy braces in think blocks
        brace_match = re.search(r'(?s)(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text)
        if brace_match:
            json_str2 = brace_match.group(1)
            json_str2 = re.sub(r',\s*(?=\}|\])', '', json_str2)
            json_str2 = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str2)
            json_str2 = re.sub(r'[\x00-\x1F\x7F]', '', json_str2)
            try:
                return json.loads(json_str2)
            except json.JSONDecodeError:
                pass
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences and line endings
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if 'CTRL+C' in payload:
        parts = re.split(r'(CTRL\+C)', payload)
        chunks = []
        for p in parts:
            if p == 'CTRL+C':
                chunks.extend(['CTRL+C', 'ENTER'])
            elif p.strip():
                chunks.extend(chunk_transport(p.strip(), max_chunk))
        return chunks
    # Split preserving newlines
    lines = re.split(r'([\n])', payload)
    chunks = []
    i = 0
    while i < len(lines):
        part = lines[i]
        if part in ('\n', ''):
            i += 1
            continue
        if len(part) > max_chunk:
            for j in range(0, len(part), max_chunk):
                sub = part[j:j + max_chunk]
                chunks.append(sub)
                if j + max_chunk < len(part):
                    chunks.append('ENTER')
        else:
            chunks.append(part)
        i += 1
    # Map newlines to ENTER, dedup consecutive ENTERs, ensure trailing ENTER unless already present
    result = []
    for c in chunks:
        if c == '\n':
            if result and result[-1] != 'ENTER':
                result.append('ENTER')
        else:
            result.append(c)
    if result and payload.rstrip() and (not result or result[-1] != 'ENTER'):
        result.append('ENTER')
    while len(result) > 1 and result[-1] == 'ENTER' and result[-2] == 'ENTER':
        result.pop()
    return result

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands or tracebacks; allow after repeated rejections when task_complete. Reject suboptimal, missing deliverable, or voice blocking notices only after at least one prior rejection."""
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
    # Reject suboptimal or missing deliverable or voice block notices (only after >=1 rejection to avoid blocking first feasible notice)
    notice = proposed_finish.get('notice', '') or ''
    lower_notice = notice.lower()
    if consec_rejects >= 1:
        for kw in ["optim", "bound", "feasib", "score"]:
            if kw in lower_notice:
                return False, "suboptimal"
        for kw in ["result.json", "deliverable", "file", "missing", "register"]:
            if kw in lower_notice:
                return False, "missing deliverable"
        for kw in ["caller", "speak", "speaking", "silence", "turn", "hang", "voice", "block"]:
            if kw in lower_notice:
                return False, "voice block"
    return True, ""