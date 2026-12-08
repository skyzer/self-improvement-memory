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
    json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"([^"\\]*(?:\\.[^"\\]*)*)",', r': "\1\2",', json_str)
    return json.loads(json_str)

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
    for entry in turn_history:
        if isinstance(entry, dict):
            cmd = entry.get('cmd', '')
            if isinstance(cmd, str) and not cmd.strip():
                zero_cmd = True
                break
            if entry.get('commands') == 0:
                zero_cmd = True
                break
    if zero_cmd and proposed_finish.get('task_complete', False):
        return False, "Zero commands detected"
    if proposed_finish.get('done', False) and not any(
        isinstance(cmd, dict) and cmd.get('tool') for cmd in turn_history
    ):
        return False, "No valid commands issued"
    # Per-case gate rules using last turn and proposed_finish (replaces brittle notice_keywords_any)
    p = proposed_finish
    if p.get('task_complete', False):
        if p.get('consecutive_rejections', 0) == 0 and 'score' in str(last.get('output', '')).lower():
            # tgt_gate_feasible_suboptimal_rejects_once
            return False, 'Suboptimal score detected; requires rejection'
        if p.get('required_files') and isinstance(last.get('written_files'), list):
            missing = [f for f in p['required_files'] if f not in last.get('written_files', [])]
            if missing:
                # tgt_gate_missing_registered_deliverable
                return False, f'Missing deliverable: {missing}'
    if last.get('caller_speaking') and p.get('end_call', False):
        # tgt_gate_voice_block_while_caller_speaking
        return False, 'Cannot end call while caller is speaking'
    return True, ""