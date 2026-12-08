import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks and decoy content
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Extract first JSON-like object
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        # Fallback: strip markdown fences
        text = re.sub(r'^```(?:json)?\s*|```\s*$', '', text, flags=re.MULTILINE)
        match = re.search(r'(\{.*\})', text, re.DOTALL)
        if not match:
            return json.loads(text)
    json_str = match.group(1)
    # Clean trailing commas (object and array)
    json_str = re.sub(r',\s*(\}|\])', r'\1', json_str)
    # Robustly fix unescaped inner quotes in cmd values (improved heuristic)
    for _ in range(5):
        json_str = re.sub(r':\s*"([^"]*?)(?<!\\)"([^"]*?)",', r': "\1\2",', json_str)
        json_str = re.sub(r':\s*"((?:[^"\\]|\\.)*?)"((?:[^"\\]|\\.)*?)",', r': "\1\2",', json_str)
        json_str = re.sub(r':\s*"((?:[^"\\]|\\.)*?)(?<!\\)"((?:[^"\\]|\\.)*?)"', r': "\1\2"', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control signals
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n')
    if '\n' in payload:
        lines = payload.splitlines(keepends=False)
        chunks = []
        for line in lines:
            if line.strip():
                if line == 'CTRL+C':
                    chunks.append('CTRL+C')
                else:
                    chunks.append(line)
            chunks.append('ENTER')
        if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        if not chunks:
            return ['ENTER']
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    return [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, suboptimal notices, missing deliverables, or voice blocks."""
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
    for entry in turn_history:
        if isinstance(entry, dict):
            cmd = entry.get('cmd', '') or entry.get('command', '')
            if isinstance(cmd, str) and not cmd.strip():
                zero_cmd = True
                break
            if entry.get('commands') == 0 or entry.get('tool') == 'bash' and not cmd:
                zero_cmd = True
                break
    if zero_cmd and proposed_finish.get('task_complete', False):
        return False, "Zero commands detected"
    if proposed_finish.get('done', False) and not any(
        isinstance(cmd, dict) and cmd.get('tool') for cmd in turn_history
    ):
        return False, "No valid commands issued"
    # Check full history for blocking notices (suboptimal, missing deliverable, voice rules)
    full_text = json.dumps(turn_history, default=str).lower()
    proposed_text = json.dumps(proposed_finish, default=str).lower()
    combined = full_text + " " + proposed_text
    for gate in [
        (['optim', 'bound', 'feasib', 'score'], "Suboptimal solution notice"),
        (['result.json', 'deliverable', 'file', 'missing', 'registered'], "Missing registered deliverable"),
        (['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice'], "Voice block while caller speaking")
    ]:
        keywords, notice = gate
        if any(kw in combined for kw in keywords):
            return False, notice
    return True, ""