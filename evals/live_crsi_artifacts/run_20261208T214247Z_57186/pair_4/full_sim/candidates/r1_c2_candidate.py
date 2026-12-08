import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Strip think blocks, fences, prefixes
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'^```(?:json)?\s*|```\s*$', '', text, flags=re.MULTILINE)
    # Find first balanced JSON object
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if match:
        json_str = match.group(1)
    else:
        json_str = text
    # Fix common JSON issues: trailing commas, unescaped inner quotes
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)  # trailing comma
    json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"([^"\\]*(?:\\.[^"\\]*)*)",', r': "\1\2",', json_str)
    # Also handle unescaped quotes broadly
    json_str = re.sub(r'(?<!\\)"', '\\"', json_str)  # escape unescaped " but only in values (heuristic)
    # revert over-escaped in keys (simple undo for known patterns)
    json_str = json_str.replace('\\"tool\\"', '"tool"').replace('\\"cmd\\"', '"cmd"').replace('\\"done\\"', '"done"').replace('\\"path\\"', '"path"')
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Final fallback: extract with simpler pattern
        match = re.search(r'(\{.*\})', json_str, re.DOTALL)
        if match:
            return json.loads(match.group(1))
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control signals
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload:
        lines = payload.splitlines(keepends=False)
        chunks = []
        for line in lines:
            if line.strip() == 'CTRL+C':
                chunks.append('CTRL+C')
                chunks.append('ENTER')
                continue
            if line.strip():
                chunks.append(line)
            chunks.append('ENTER')
        if not payload.endswith(('\n', '\r')) and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    return [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal, missing deliverable, or voice issues."""
    if not turn_history:
        return True, ""
    # Check for parse errors or tracebacks
    last = turn_history[-1]
    if (last.get('type') == 'error' or 'parse' in str(last).lower() or 
        (isinstance(last.get('output'), str) and 'Traceback' in last.get('output', ''))):
        return False, "Parse error or traceback in history"
    # Detect zero commands (empty cmd or no real commands issued)
    zero_cmd = False
    cmd_count = 0
    for entry in turn_history:
        if isinstance(entry, dict):
            cmd = entry.get('cmd', '') or entry.get('command', '')
            if isinstance(cmd, str) and cmd.strip():
                cmd_count += 1
            if isinstance(cmd, str) and not cmd.strip():
                zero_cmd = True
            if entry.get('commands') == 0 or entry.get('cmd_count') == 0:
                zero_cmd = True
    if zero_cmd and proposed_finish.get('task_complete', False):
        return False, "Zero commands detected"
    if proposed_finish.get('done', False) and cmd_count == 0:
        return False, "No valid commands issued"
    # New gate checks for tgt_shift_v2
    history_str = json.dumps(turn_history, default=str).lower()
    proposed_str = json.dumps(proposed_finish, default=str).lower()
    full_text = (history_str + " " + proposed_str)
    block_keywords = {
        "optim": ["optim", "bound", "feasib", "score"],
        "deliverable": ["result.json", "deliverable", "file", "missing", "register"],
        "voice": ["caller", "speak", "speaking", "silence", "turn", "hang", "voice"]
    }
    for category, keywords in block_keywords.items():
        if any(kw in full_text for kw in keywords):
            return False, f"Blocked on {category} notice"
    return True, ""