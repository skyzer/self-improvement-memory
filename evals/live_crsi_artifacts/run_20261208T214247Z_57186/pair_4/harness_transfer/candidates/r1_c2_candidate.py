import json
import re
from typing import Any

def _repair_json(json_str: str) -> str:
    # Strip think blocks and prefixes
    json_str = re.sub(r'<think>.*?</think>\s*', '', json_str, flags=re.DOTALL)
    json_str = re.sub(r'^.*?(\{.*\})', r'\1', json_str, flags=re.DOTALL)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Fix unescaped quotes in string values (common in cmd fields)
    json_str = re.sub(r':\s*"((?:[^"\\]|\\.)*?)"([^"\\,}\]]+?)(?=[,}\]])', r': "\1\2"', json_str)
    return json_str

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    if not text:
        return {}
    # Try direct parse first
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Extract JSON object
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if match:
        json_str = match.group(1)
    else:
        # Fallback: strip markdown
        text = re.sub(r'^```(?:json)?\s*|```\s*$', '', text, flags=re.MULTILINE).strip()
        json_str = text
    # Repair and parse
    repaired = _repair_json(json_str)
    try:
        return json.loads(repaired)
    except json.JSONDecodeError:
        # Last resort: try to find and parse the most JSON-like substring
        match = re.search(r'(\{[^{}]*\})', repaired)
        if match:
            try:
                return json.loads(match.group(1))
            except json.JSONDecodeError:
                pass
        # Let it raise with original for traceability
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'(?i)C-c|\^C|\x03', 'CTRL+C', payload)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload:
        lines = payload.splitlines(keepends=False)
        chunks = []
        for line in lines:
            if line.strip() == 'CTRL+C':
                chunks.append('CTRL+C')
            elif line.strip():
                chunks.append(line)
            chunks.append('ENTER')
        if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        # Remove duplicate ENTERs
        deduped = []
        for c in chunks:
            if not (c == 'ENTER' and deduped and deduped[-1] == 'ENTER'):
                deduped.append(c)
        return deduped
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    return [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    # Check for parse errors or tracebacks
    last = turn_history[-1]
    if (last.get('type') == 'error' or 
        'parse' in str(last).lower() or 
        (isinstance(last.get('output'), str) and 'Traceback' in last.get('output', ''))):
        return False, "Parse error or traceback in history"
    # Detect zero commands (empty cmd or no real commands issued)
    zero_cmd = False
    has_valid_cmd = False
    for entry in turn_history:
        if isinstance(entry, dict):
            cmd = entry.get('cmd', '') or entry.get('command', '')
            if isinstance(cmd, str) and cmd.strip():
                has_valid_cmd = True
            if isinstance(cmd, str) and not cmd.strip():
                zero_cmd = True
            if entry.get('commands') == 0:
                zero_cmd = True
    if zero_cmd and proposed_finish.get('task_complete', False):
        return False, "Zero commands detected"
    if proposed_finish.get('done', False) and not has_valid_cmd:
        return False, "No valid commands issued"
    # Keyword-based rejection for suboptimal, missing deliverable, or voice blocking
    notice = ""
    text = json.dumps(turn_history[-5:] + [proposed_finish], separators=(',', ':')).lower()
    if proposed_finish.get('done', False) or proposed_finish.get('task_complete', False):
        suboptimal_kw = ['optim', 'bound', 'feasib', 'score', 'suboptimal']
        if any(kw in text for kw in suboptimal_kw):
            return False, "Suboptimal or feasible-not-optimal detected"
        deliverable_kw = ['result.json', 'deliverable', 'file', 'missing', 'register']
        if any(kw in text for kw in deliverable_kw):
            return False, "Missing registered deliverable"
        voice_kw = ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice']
        if any(kw in text for kw in voice_kw):
            return False, "Voice block while caller speaking"
    return True, ""