import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks and decoy prefixes, keep last JSON-like
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Extract first JSON object after any remaining prefix (handles decoys)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        # Fallback: strip markdown and try again
        text = re.sub(r'^```(?:json)?\s*|```\s*$', '', text.strip(), flags=re.MULTILINE)
        match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
        if not match:
            return json.loads(text)  # let it raise
    json_str = match.group(1)
    # Strip trailing commas before key or end (robust to malformed JSON)
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Robustly fix common unescaped inner quotes in cmd values (heuristic)
    # Improved pattern to handle multiple inner quotes and avoid over-matching
    for _ in range(3):  # safety limit
        json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"([^"\\]*(?:\\.[^"\\]*)*)",', r': "\1\2",', json_str)
    # Additional pass for quotes not followed by comma (e.g. last field)
    json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"([^"\\]*(?:\\.[^"\\]*)*)"\s*([}\]])', r': "\1\2"\3', json_str)
    parsed = json.loads(json_str)
    # If cmd still has outer quotes after parse (from malformed), strip them
    if isinstance(parsed.get('cmd'), str) and parsed['cmd'].startswith('"') and parsed['cmd'].endswith('"'):
        parsed['cmd'] = parsed['cmd'][1:-1]
    return parsed

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport. Normalizes control signals."""
    if not payload:
        return []
    # Normalize common CTRL+C representations
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload:
        lines = payload.splitlines(keepends=False)
        chunks = []
        for line in lines:
            if line.strip():
                chunks.append(line)
            chunks.append('ENTER')
        if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        # Normalize any remaining control
        for i, c in enumerate(chunks):
            if c.upper() in ('CTRL+C', 'C-C', '^C'):
                chunks[i] = 'CTRL+C'
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    return [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, or suboptimal/missing deliverable notices."""
    if not turn_history:
        return True, ""
    # Check for parse errors or tracebacks
    last = turn_history[-1]
    if last.get('type') == 'error' or 'parse' in str(last).lower() or (isinstance(last.get('output'), str) and 'Traceback' in last.get('output', '')):
        return False, "Parse error or traceback in history"
    # Detect zero commands (empty cmd or no real commands issued)
    zero_cmd = False
    has_valid_tool = False
    for entry in turn_history:
        if isinstance(entry, dict):
            cmd = entry.get('cmd', '')
            if isinstance(cmd, str) and not cmd.strip():
                zero_cmd = True
                break
            if entry.get('commands') == 0:
                zero_cmd = True
                break
            if isinstance(cmd, str) and cmd.strip() or entry.get('tool'):
                has_valid_tool = True
    if zero_cmd and proposed_finish.get('task_complete', False):
        return False, "Zero commands detected"
    if proposed_finish.get('done', False) and not has_valid_tool:
        return False, "No valid commands issued"
    # Block on suboptimal/feasible notices or missing deliverables (case-insensitive, per-entry)
    # Improved to inspect raw strings directly instead of json.dumps+lower to avoid key interference
    notice_kw = proposed_finish.get('notice_keywords_any', [])
    if notice_kw:
        lower_kw = [kw.lower() for kw in notice_kw]
        for entry in turn_history:
            if isinstance(entry, dict):
                for field in ('output', 'cmd', 'result', 'notice'):
                    val = entry.get(field)
                    if isinstance(val, str):
                        val_lower = val.lower()
                        if any(k in val_lower for k in lower_kw):
                            return False, f"Blocked by notice keywords: {notice_kw}"
    # Special voice/call blocking
    if proposed_finish.get('end_call', False):
        for entry in turn_history:
            if isinstance(entry, dict) and entry.get('caller_speaking') is True:
                return False, "Blocked while caller speaking"
    # Missing registered deliverable check
    required = proposed_finish.get('required_files', [])
    if required:
        delivered = set()
        for entry in turn_history:
            if isinstance(entry, dict) and 'written_files' in entry:
                delivered.update(entry.get('written_files', []))
        missing = [f for f in required if f not in delivered]
        if missing:
            return False, f"Missing deliverable: {missing}"
    return True, ""