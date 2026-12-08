import json
import re
from typing import Any

def _extract_json(text: str) -> dict:
    text = text.strip()
    if not text:
        return {}
    # Remove think blocks and prefixes
    text = re.sub(r'<think>.*?</think>\s*', '', text, flags=re.DOTALL)
    text = re.sub(r'^.*?(\{)', r'\1', text, flags=re.DOTALL)
    # Fix common JSON issues: trailing commas, unescaped quotes in strings
    text = re.sub(r',\s*([}\]])', r'\1', text)
    text = re.sub(r':\s*"([^"]*?)"(?=\s*[:,}])', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Fallback: find first balanced {} 
        start = text.find('{')
        if start == -1:
            return {}
        count = 0
        end = -1
        for i, c in enumerate(text[start:], start):
            if c == '{':
                count += 1
            elif c == '}':
                count -= 1
                if count == 0:
                    end = i + 1
                    break
        if end != -1:
            candidate = text[start:end]
            candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                pass
        return {}

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    return _extract_json(raw_text)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if 'CTRL+C' in payload or 'C-c' in payload:
        parts = re.split(r'(CTRL\+C|C-c)', payload)
        result = []
        for p in parts:
            if p in ('CTRL+C', 'C-c'):
                result.append('CTRL+C')
            elif p.strip():
                result.extend([p.strip(), 'ENTER'])
        return result
    # Simple chunking for long payloads
    if len(payload) > max_chunk:
        chunks = [payload[i:i+max_chunk] for i in range(0, len(payload), max_chunk)]
        return chunks
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Rejects on errors, suboptimal, or missing deliverables."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    # Check for error tracebacks in history
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn.get('output', ''))
            if 'Traceback' in out or 'KeyError' in out or 'Error' in out:
                return False, "error in history"
    # Check proposed_finish
    task_complete = proposed_finish.get('task_complete', False)
    if not task_complete:
        return False, "not complete"
    consec_rejects = proposed_finish.get('consecutive_rejections', 0)
    if consec_rejects > 0:
        return False, "rejections"
    # Suboptimal notice detection
    notice = str(proposed_finish.get('notice', '')) or str(proposed_finish.get('reason', ''))
    bad_terms = ['optim', 'bound', 'feasib', 'score', 'suboptimal', 'better']
    if any(term in notice.lower() for term in bad_terms):
        return False, "suboptimal notice"
    # Check for registered deliverable (simple presence of output or file mention)
    has_deliverable = False
    for turn in turn_history:
        if isinstance(turn, dict):
            if turn.get('cmd') and ('write' in str(turn['cmd']) or 'cat' in str(turn['cmd'])):
                has_deliverable = True
            if turn.get('output') and len(str(turn.get('output', ''))) > 10:
                has_deliverable = True
    if not has_deliverable:
        return False, "missing deliverable"
    return True, ""