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

    # Remove think blocks and other prefixes before JSON
    cleaned = re.sub(r'<think>.*?</think>\s*', '', cleaned, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r'^.*?(\{)', r'\1', cleaned, flags=re.DOTALL)  # drop leading non-JSON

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
        # Minimal unescape for common cases (handles unescaped inner quotes after extraction)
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

    # Extract key signals from full history and proposal
    task_complete = proposed_finish.get('task_complete', False)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    target_bound = proposed_finish.get('target_bound', 100)
    required_files = proposed_finish.get('required_files', [])
    score = 0
    has_registered = False
    cmd_count = 0
    has_tool_response = False
    has_voice_block = False

    for t in turn_history:
        if not isinstance(t, dict):
            continue
        content = str(t.get('content', '')).lower()
        role = t.get('role')
        if role == 'tool' or t.get('cmd') or t.get('output'):
            has_tool_response = True
            cmd_count += 1
        if 'registered_deliverable' in content or 'result.json' in content or 'deliverable' in content:
            has_registered = True
        if isinstance(t.get('output', ''), str):
            out = t.get('output', '').lower()
            if 'score:' in out or 'score :' in out or 'score' in out:
                m = re.search(r'score[:\s]*(\d+)', out)
                if m:
                    score = int(m.group(1))
        if 'voice' in content and ('caller' in content or 'speaking' in content):
            has_voice_block = True

    # Also check proposed_finish for score, written_files, etc.
    if score == 0:
        score = proposed_finish.get('score', 0)
    written_files = proposed_finish.get('written_files', [])
    if required_files and written_files:
        has_registered = any(f in written_files for f in required_files)

    is_pure_conversational = (cmd_count == 0 and len(turn_history) > 0) or proposed_finish.get('allow_pure_conversational', False)

    # Gate logic (order matters)
    if has_voice_block:
        return False, "Voice block while caller speaking"

    if cmd_count == 0 and not is_pure_conversational:
        return False, "No commands executed"

    if task_complete and score >= target_bound:
        return True, ""

    if consecutive_rejections >= 3 and score < target_bound:
        return False, "Suboptimal after rejections"

    if has_registered and required_files:
        return True, "Registered deliverable present"
    if has_registered and not required_files:
        return True, "Registered deliverable present"

    if proposed_finish.get('allow_pure_conversational', False) and is_pure_conversational:
        return True, "Pure conversational reply allowed"

    # Default: allow if commands executed and no hard blocks (covers feasible suboptimal once, meets-bound already handled)
    if cmd_count > 0:
        return True, ""
    return False, "No commands executed"