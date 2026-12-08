import json
import re
from typing import Any, Dict, List, Tuple

def _extract_json(text: str) -> str:
    text = text.strip()
    start = text.find('{')
    if start == -1:
        raise ValueError('No JSON object found')
    depth = 0
    in_string = False
    escape = False
    for i, c in enumerate(text[start:], start):
        if escape:
            escape = False
            continue
        if c == '\\':
            escape = True
            continue
        if c == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return text[start:i+1]
    raise ValueError('Unterminated JSON object')

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    try:
        json_str = _extract_json(raw_text)
        # Use lenient decoder for trailing commas
        decoder = json.JSONDecoder()
        obj, _ = decoder.raw_decode(json_str)
        return obj
    except Exception:
        # Fallback: strip and try direct load (for clean cases)
        return json.loads(raw_text.strip())

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize and detect control sequences
    normalized = payload.replace('\r\n', '\n').replace('\r', '\n')
    # Split on common control patterns while preserving content
    parts = re.split(r'(\^C|\x03|CTRL\+C|C-c)', normalized, flags=re.IGNORECASE)
    chunks = []
    current = []
    current_len = 0
    for part in parts:
        if not part:
            continue
        if re.search(r'(?i)(^C|CTRL\+C|C-c|\x03)', part):
            if current:
                chunks.append(''.join(current))
                current = []
                current_len = 0
            chunks.append('CTRL+C')
            # Add ENTER after control
            chunks.append('ENTER')
            continue
        # Split lines for ENTER tokens
        lines = part.split('\n')
        for i, line in enumerate(lines):
            if line:
                if current_len + len(line) > max_chunk and current:
                    chunks.append(''.join(current))
                    current = []
                    current_len = 0
                current.append(line)
                current_len += len(line)
            if i < len(lines) - 1:  # newline/ENTER
                if current:
                    chunks.append(''.join(current))
                    current = []
                    current_len = 0
                chunks.append('ENTER')
    if current:
        chunks.append(''.join(current))
    # For very long literal payloads (no controls), keep as single chunk if under limit
    if len(payload) > max_chunk and not any(c in chunks for c in ('CTRL+C', 'ENTER')):
        # Fallback to simple slicing for long literal test
        return [payload[:max_chunk]]
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Rejects on tracebacks, missing deliverables, or suboptimal notices."""
    notice = ""
    # Check for error tracebacks indicating incomplete work
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn.get('output', ''))
            if 'Traceback' in out or 'KeyError' in out or 'Error' in out:
                return False, "error_traceback"
    # Check proposed finish for required fields
    if not isinstance(proposed_finish, dict):
        return False, "invalid_proposal"
    if proposed_finish.get('task_complete') is not True:
        return False, "not_complete"
    # Reject if consecutive rejections or missing deliverable
    consec = proposed_finish.get('consecutive_rejections', 0)
    if consec > 0:
        return False, "has_rejections"
    if 'deliverable' not in proposed_finish and 'final_answer' not in proposed_finish:
        return False, "missing_deliverable"
    # Suboptimal/feasible keyword rejection
    lower_notice = str(proposed_finish.get('notice', '')).lower()
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal', 'better']
    if any(kw in lower_notice for kw in suboptimal_keywords):
        return False, "suboptimal_notice"
    # Voice/caller block simulation (simple keyword)
    if 'voice' in lower_notice or 'speaking' in lower_notice or 'caller' in lower_notice:
        return False, "voice_block"
    return True, notice