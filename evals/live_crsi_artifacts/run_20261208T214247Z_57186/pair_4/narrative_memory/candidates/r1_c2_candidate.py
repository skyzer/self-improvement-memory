import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract FIRST JSON object only (stops at first balanced }, prevents think-block decoys and extra data)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        # Fallback: strip markdown fences and retry
        text = re.sub(r'^```(?:json)?\s*|```\s*$', '', text.strip(), flags=re.MULTILINE)
        match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
        if not match:
            return json.loads(text)  # let it raise
    json_str = match.group(1)
    # Repair trailing commas (common in LLM output)
    json_str = re.sub(r',\s*(\s*[}\]])', r'\1', json_str)
    # Robustly fix unescaped inner quotes in cmd values via heuristic (handles "error" etc.)
    for _ in range(3):  # safety limit
        json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"([^"\\]*(?:\\.[^"\\]*)*)",', r': "\1\2",', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport; canonicalize CTRL+C variants."""
    if not payload:
        return []
    # Normalize control signals (C-c, ^C, ctrl-c, etc.) -> CTRL+C
    payload = re.sub(r'(?i)(?:\^C|C-c|ctrl\+?c|control\+?c)', 'CTRL+C', payload)
    # Handle line-based input with ENTER tokens
    if '\n' in payload or '\r' in payload:
        # Normalize line endings
        payload = payload.replace('\r\n', '\n').replace('\r', '\n')
        lines = payload.split('\n')
        chunks = []
        for i, line in enumerate(lines):
            if line.strip():
                if line == 'CTRL+C':
                    chunks.append('CTRL+C')
                else:
                    chunks.append(line)
            if i < len(lines) - 1 or payload.endswith(('\n', '\r')):
                chunks.append('ENTER')
        # Avoid trailing ENTER if original did not end with newline (but keep for CTRL+C)
        if chunks and chunks[-1] == 'ENTER' and not payload.endswith(('\n', '\r')) and not any(c == 'CTRL+C' for c in chunks[:-1]):
            chunks.pop()
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    return [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, or specific notice keywords."""
    if not turn_history:
        return True, ""
    # Check for parse errors or tracebacks
    last = turn_history[-1]
    if (last.get('type') == 'error' or 'parse' in str(last).lower() or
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
            if entry.get('commands') == 0 or not any(isinstance(c, dict) and c.get('tool') for c in turn_history):
                zero_cmd = True
                break
    if zero_cmd and proposed_finish.get('task_complete', False):
        return False, "Zero commands detected"
    if proposed_finish.get('done', False) and not any(
        isinstance(cmd, dict) and cmd.get('tool') for cmd in turn_history
    ):
        return False, "No valid commands issued"
    # Keyword-based blocking for suboptimal, missing deliverables, voice blocks etc.
    notice_text = str(proposed_finish).lower() + ' ' + str(turn_history[-3:]).lower()
    block_keywords = ["optim", "bound", "feasib", "score", "result.json", "deliverable", "file", "missing",
                      "caller", "speak", "silence", "turn", "hang", "voice", "block"]
    for kw in block_keywords:
        if kw in notice_text:
            return False, f"Blocked by notice keyword: {kw}"
    return True, ""