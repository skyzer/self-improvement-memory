import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove <think>...</think> blocks
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Extract first JSON-like object with better handling for inner quotes
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Clean trailing commas (object or array)
    json_str = re.sub(r',\s*(}|])', r'\1', json_str)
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
    if last.get('error') or 'traceback' in history_str or 'parse error' in history_str:
        return False, "Blocked due to error/traceback/parse error"
    cmds = [t for t in turn_history if t.get('tool') == 'bash' or 'cmd' in str(t)]
    if len(cmds) == 0:
        return False, "Blocked: zero commands executed"
    # Check proposed_finish or history for blocking notice keywords
    check_text = str(proposed_finish).lower() + ' ' + history_str
    if isinstance(proposed_finish, dict):
        if proposed_finish.get('task_complete'):
            # Suboptimal score / bound / feasible check: allow if score >= target_bound
            output = str(last.get('output', '')).lower()
            target = proposed_finish.get('target_bound', 0)
            if target > 0:
                score_match = re.search(r'score[:\s]*(\d+)', output)
                score = int(score_match.group(1)) if score_match else 0
                if 'all checks passed' in output and score >= target:
                    pass  # feasible, allow
                else:
                    return False, 'Blocked by suboptimal score/bound/feasibility'
            # Missing registered deliverable / required files
            required = proposed_finish.get('required_files', [])
            written = last.get('written_files', [])
            if required and not any(f in written for f in required):
                return False, 'Blocked: missing registered deliverable'
            # Voice block while caller speaking
            if proposed_finish.get('end_call') and last.get('caller_speaking'):
                return False, 'Blocked: voice turn / caller speaking / silence'
        if 'notice_keywords_any' in proposed_finish:
            keywords = proposed_finish.get('notice_keywords_any', [])
            if any(kw.lower() in check_text for kw in keywords):
                return False, f"Blocked by notice keyword: {keywords}"
    return True, ""