import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks and decoy JSON
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)
    # Extract first JSON-like object
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Clean trailing commas
    json_str = re.sub(r',\s*(}|])', r'\1', json_str)
    # Fix unescaped quotes inside string values (esp. cmd) by re-escaping
    json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"', lambda m: ': ' + json.dumps(m.group(1)), json_str)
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
        # Re-apply cleaning
        json_str = re.sub(r',\s*(}|])', r'\1', json_str)
        json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"', lambda m: ': ' + json.dumps(m.group(1)), json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload or 'CTRL+C' in payload:
        # Split on newlines and control, add ENTER
        parts = re.split(r'(\n|CTRL\+C)', payload)
        chunks = []
        for part in parts:
            if not part:
                continue
            if part == '\n':
                chunks.append('ENTER')
            elif part == 'CTRL+C':
                chunks.append('CTRL+C')
            elif part.strip():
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
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, tracebacks, or specific notice keywords."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    if last.get('error') or 'traceback' in str(last).lower():
        return False, "Blocked due to error/traceback"
    cmds = [t for t in turn_history if t.get('tool') == 'bash' or 'cmd' in t]
    if len(cmds) == 0:
        return False, "Blocked: zero commands executed"
    # Simple parse error check via history flags
    if any('parse' in str(t).lower() and 'error' in str(t).lower() for t in turn_history):
        return False, "Blocked due to parse error"
    # Targeted checks replacing broad reject_patterns
    finish_str = str(proposed_finish).lower()
    hist_str = str(turn_history[-5:]).lower()
    # Optim: block only if task_complete but score < bound (no_deadlock_at_3, feasible_meets_bound_allows)
    if proposed_finish.get("task_complete"):
        bound = proposed_finish.get("target_bound", 0)
        if "score" in hist_str:
            score_match = re.search(r'score[:\s]*(\d+)', hist_str)
            score = int(score_match.group(1)) if score_match else 0
            if score < bound:
                return False, "Blocked: optim notice detected"
    # Deliverable: allow if required_files are in written_files (registered_deliverable_present)
    if proposed_finish.get("task_complete") and proposed_finish.get("required_files"):
        req_files = set(proposed_finish["required_files"])
        written = set()
        for t in turn_history:
            if isinstance(t.get("written_files"), list):
                written.update(t["written_files"])
        if not req_files.issubset(written):
            return False, "Blocked: deliverable notice detected"
    # Voice: block while caller_speaking or recent silence when end_call; support notice_keywords_any
    if proposed_finish.get("end_call"):
        if last.get("caller_speaking") or last.get("silence_ms", 0) > 0:
            return False, "Blocked: voice notice detected"
        return True, ""
    if proposed_finish.get("notice_keywords_any"):
        keywords = [k.lower() for k in proposed_finish["notice_keywords_any"]]
        last_lower = str(last).lower()
        if any(k in last_lower for k in keywords):
            return False, "Blocked: voice notice detected"
    return True, ""