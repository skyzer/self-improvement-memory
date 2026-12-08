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
    # Robust fix for quotes in values (handles both escaped and literal " in cmd strings)
    json_str = re.sub(r':\s*"(.*?)"(?=\s*[,}])', lambda m: ': ' + json.dumps(m.group(1).replace('\\"', '"')), json_str, flags=re.DOTALL)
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
        json_str = re.sub(r':\s*"(.*?)"(?=\s*[,}])', lambda m: ': ' + json.dumps(m.group(1).replace('\\"', '"')), json_str, flags=re.DOTALL)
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
    hist_str = str(turn_history[-5:]).lower()
    finish = proposed_finish
    # Error / parse / zero-cmd guards (always first)
    if last.get('error') or 'traceback' in str(last).lower():
        return False, "Blocked due to error/traceback"
    if any('parse' in str(t).lower() and 'error' in str(t).lower() for t in turn_history):
        return False, "Blocked due to parse error"
    cmds = [t for t in turn_history if t.get('tool') == 'bash' or 'cmd' in t]
    if len(cmds) == 0:
        return False, "Blocked: zero commands executed"
    # Voice gate: block on caller_speaking (tgt_gate_voice_block_while_caller_speaking); allow end_call on silence
    if finish.get("end_call"):
        if last.get("caller_speaking"):
            return False, "Blocked: voice notice detected"
        if last.get("silence_ms", 0) > 0:
            return True, ""
    # Optim gate: block only on unmet bound when task_complete (tgt_keep_no_deadlock_at_3)
    if finish.get("task_complete"):
        bound = finish.get("target_bound", 0)
        if "score" in hist_str:
            score_match = re.search(r'score[:\s]*(\d+)', hist_str)
            score = int(score_match.group(1)) if score_match else 0
            if score < bound:
                return False, "Blocked: optim notice detected"
    # Deliverable gate
    if finish.get("task_complete") and finish.get("required_files"):
        req_files = set(finish["required_files"])
        written = set()
        for t in turn_history:
            if isinstance(t.get("written_files"), list):
                written.update(t["written_files"])
        if not req_files.issubset(written):
            return False, "Blocked: deliverable notice detected"
    return True, ""