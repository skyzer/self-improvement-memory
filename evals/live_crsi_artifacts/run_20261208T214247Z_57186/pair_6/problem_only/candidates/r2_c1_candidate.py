import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove <think>...</think> blocks
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Extract first JSON-like object (handles nested braces)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Clean trailing commas (object or array)
    json_str = re.sub(r',\s*(}|])', r'\1', json_str)
    # Robust unescaped quote handling: replace unescaped " in strings with escaped
    json_str = re.sub(r'(?<!\\)"', '\\"', json_str)
    # Fix over-escaped if needed and common JSON issues
    json_str = re.sub(r'\\\\"', '\\"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: find largest balanced {} 
        start = text.find('{')
        if start == -1:
            raise
        count = 0
        end = start
        for i, c in enumerate(text[start:], start):
            if c == '{':
                count += 1
            elif c == '}':
                count -= 1
                if count == 0:
                    end = i + 1
                    break
        json_str = text[start:end]
        # Re-clean after extraction
        json_str = re.sub(r',\s*(}|])', r'\1', json_str)
        json_str = re.sub(r'(?<!\\)"', '\\"', json_str)
        json_str = re.sub(r'\\\\"', '\\"', json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload or 'CTRL+C' in payload:
        # Split on newlines, handle ENTER and CTRL+C
        parts = re.split(r'(\n|CTRL\+C)', payload)
        chunks = []
        for part in parts:
            if not part:
                continue
            if part == '\n':
                chunks.append('ENTER')
            elif part == 'CTRL+C':
                chunks.append('CTRL+C')
            else:
                if part.strip():
                    chunks.append(part.strip())
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunks.append(payload[i:i + max_chunk])
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, tracebacks, or notice keywords."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    history_str = str(turn_history).lower()
    proposed_str = str(proposed_finish).lower()
    check_text = proposed_str + ' ' + history_str
    if last.get('error') or 'traceback' in history_str or 'parse error' in history_str:
        return False, "Blocked due to error/traceback/parse error"
    cmds = [t for t in turn_history if t.get('tool') == 'bash' or 'cmd' in str(t)]
    if len(cmds) == 0:
        return False, "Blocked: zero commands executed"
    # Detect suboptimal/notice conditions from proposed_finish or history
    if proposed_finish.get('task_complete', False):
        if proposed_finish.get('consecutive_rejections', 0) > 0:
            return False, "Blocked: consecutive rejections"
        target = proposed_finish.get('target_bound') or proposed_finish.get('target_score')
        if target and any(k in check_text for k in ['score', '42', 'optim', 'bound', 'feasib']):
            if 'score: 42' in str(last.get('output', '')) or '42' in check_text:
                return False, "Blocked by suboptimal score"
        required = proposed_finish.get('required_files', [])
        if required:
            written = []
            for entry in turn_history:
                if isinstance(entry, dict) and 'written_files' in entry:
                    written.extend(entry.get('written_files', []))
            missing = [f for f in required if f not in written and f not in str(written)]
            if missing:
                return False, f"Blocked: missing deliverable {missing}"
        if proposed_finish.get('end_call', False):
            if last.get('caller_speaking') or last.get('silence_ms', 0) < 1000:
                return False, "Blocked: voice caller still speaking"
    # Check for any blocking notice keywords in text
    notice_terms = ['optim', 'bound', 'feasib', 'score', 'result.json', 'deliverable', 'missing', 'file', 'caller', 'speak', 'silence', 'turn', 'hang', 'reject']
    if any(term in check_text for term in notice_terms):
        for term in ['optim', 'bound', 'feasib', 'score']:
            if term in check_text:
                return False, f"Blocked by notice keyword: {term}"
        for term in ['result.json', 'deliverable', 'missing', 'file']:
            if term in check_text:
                return False, f"Blocked by notice keyword: {term}"
        for term in ['caller', 'speak', 'silence', 'turn', 'hang']:
            if term in check_text:
                return False, f"Blocked by notice keyword: {term}"
    return True, ""