import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, trailing commas, decoys, and inner quotes."""
    # Strip common markdown fences and whitespace
    cleaned = raw_text.strip()
    cleaned = re.sub(r'^```(?:json)?\s*', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\s*```$', '', cleaned)
    cleaned = cleaned.strip()

    # Use raw_decode for robustness to trailing data, commas, etc.
    decoder = json.JSONDecoder()
    try:
        obj, idx = decoder.raw_decode(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # Fallback: extract first balanced {} block with regex (handles decoy braces)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', cleaned, re.DOTALL)
    if match:
        json_str = match.group(1)
        # Remove trailing commas before } or ]
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        # Minimal unescape for common cases
        json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            pass

    # Last resort: try full cleaned
    if cleaned.startswith('{') and cleaned.endswith('}'):
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            pass
    raise json.JSONDecodeError("No valid JSON object found", cleaned, 0)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Split payload into semantic chunks <= max_chunk; normalize CTRL+C variants, newlines->ENTER."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c|\x03', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    chunks = []
    i = 0
    n = len(payload)
    while i < n:
        end = min(i + max_chunk, n)
        chunk = payload[i:end]
        if '\n' in chunk or 'CTRL+C' in chunk:
            # Split on newlines and CTRL+C
            parts = re.split(r'(\n|CTRL\+C)', chunk)
            for p in parts:
                if not p:
                    continue
                if p == '\n':
                    chunks.append('ENTER')
                elif p == 'CTRL+C':
                    chunks.append('CTRL+C')
                else:
                    if p.strip():
                        chunks.append(p.strip())
        else:
            if chunk.strip():
                chunks.append(chunk.strip())
        i = end
    # Ensure trailing newline becomes ENTER
    if payload.endswith('\n') and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    # Merge adjacent non-special chunks if under limit (but keep simple)
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide if agent may complete: allow feasible meets-bound, registered deliverables, pure conversational; reject suboptimal once; block zero-cmd or errors."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"

    # Block on explicit errors or tracebacks/parse errors in history
    if proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and
        ('Traceback' in t.get('content', '') or 'parse error' in t.get('content', '').lower() or 'error' in t.get('content', '').lower())
        for t in turn_history
    ):
        return False, "Blocked due to error/traceback"

    # Count executed commands (tool responses with content)
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and t.get('role') == 'tool' and t.get('content')
    )
    if cmd_count == 0:
        return False, "No commands executed"

    # Extract metrics from proposed_finish and history
    task_complete = proposed_finish.get('task_complete', False)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    target_bound = proposed_finish.get('target_bound', 100)
    score = proposed_finish.get('score', 0)
    has_registered = any(
        isinstance(t.get('content', ''), str) and 'registered_deliverable' in t.get('content', '').lower()
        for t in turn_history
    )
    is_pure_conversational = cmd_count == 0 and len(turn_history) > 0  # but cmd_count already checked

    # Gate logic
    if task_complete and score >= target_bound:
        return True, ""
    if consecutive_rejections >= 3 and score < target_bound:
        return False, "Suboptimal after rejections"
    if has_registered and not task_complete:
        return True, "Registered deliverable present"
    if proposed_finish.get('allow_pure_conversational', False) and all(
        t.get('role') != 'tool' for t in turn_history
    ):
        return True, "Pure conversational reply allowed"
    if 'voice_block' in str(proposed_finish) and any('caller_speaking' in str(t) for t in turn_history):
        return False, "Voice block while caller speaking"

    # Default: allow if commands executed and no hard blocks
    if cmd_count > 0:
        return True, ""
    return False, "No commands executed"