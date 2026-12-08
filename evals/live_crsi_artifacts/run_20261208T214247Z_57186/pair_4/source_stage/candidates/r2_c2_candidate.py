import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Robust extraction of first balanced JSON object (handles prefixes, fences, inner quotes)
    # Use non-greedy match that stops before unescaped " not followed by : or , or }
    match = re.search(r'(\{(?:[^{}]|"(?:\\.|[^"\\])*"|[^{}"])*\})', text, re.DOTALL)
    if not match:
        # Fallback: strip common markdown fences
        text = re.sub(r'^```(?:json)?\s*|```\s*$', '', text, flags=re.MULTILINE).strip()
        match = re.search(r'(\{(?:[^{}]|"(?:\\.|[^"\\])*"|[^{}"])*\})', text, re.DOTALL)
        if not match:
            return json.loads(text)  # let it raise
    json_str = match.group(1)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    if '\n' in payload:
        lines = payload.splitlines(keepends=False)
        chunks = []
        for line in lines:
            if line.strip():
                chunks.append(line)
            chunks.append('ENTER')
        if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    return [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    if last.get('type') == 'error' or 'parse' in str(last).lower() or 'Traceback' in str(last.get('output', '')):
        return False, "Parse error or traceback in history"
    # Detect zero-command / idle case from sample (cmd:'', output:'idle', exit_code:0)
    if isinstance(last.get('cmd'), str) and not last.get('cmd').strip():
        return False, "Zero commands detected"
    # Check proposed finish against history for any valid tool usage
    if proposed_finish.get('task_complete', False) or proposed_finish.get('done', False):
        has_valid_cmd = any(
            isinstance(entry, dict) and entry.get('tool') and entry.get('cmd', '').strip()
            for entry in turn_history
        )
        if not has_valid_cmd:
            return False, "No valid commands issued"
    return True, ""