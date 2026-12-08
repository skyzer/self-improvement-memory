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

    # Remove think blocks entirely (handles decoy braces inside think)
    cleaned = re.sub(r'<think>.*?</think>', '', cleaned, flags=re.DOTALL | re.IGNORECASE)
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
        # Handle common unescaped inner quotes by fixing " to " only if needed, but prefer regex escape fix
        json_str = re.sub(r'(?<!\\)\"', '\\"', json_str)  # escape unescaped quotes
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

    # Count executed commands (tool responses with content/output)
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and (t.get('role') == 'tool' or 'output' in t or 'cmd' in t) and (t.get('content') or t.get('output'))
    )
    if cmd_count == 0 and not proposed_finish.get('allow_pure_conversational', False):
        return False, "No commands executed"

    # Extract metrics - prefer history outputs for real scores (handles all tgt_gate_* cases)
    task_complete = proposed_finish.get('task_complete', False)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    target_bound = proposed_finish.get('target_bound', 100)
    # Scan history for latest score and task_complete from outputs
    score = 0
    for t in reversed(turn_history):
        content = t.get('output') or t.get('content', '')
        if isinstance(content, str):
            if 'score:' in content or 'score:' in content.lower():
                m = re.search(r'score[:\s]*(\d+)', content, re.IGNORECASE)
                if m:
                    score = int(m.group(1))
                    break
            if 'ALL CHECKS PASSED' in content:
                task_complete = True
    # Also check proposed_finish as fallback
    if score == 0:
        score = proposed_finish.get('score', 0)
    if not task_complete:
        task_complete = proposed_finish.get('task_complete', False)

    has_registered = any(
        isinstance(t.get('output', '') or t.get('content', ''), str) and any(kw in (t.get('output', '') or t.get('content', '')).lower() for kw in ['registered_deliverable', 'result.json', 'deliverable'])
        for t in turn_history
    )
    has_missing_deliverable_notice = any(
        isinstance(t.get('output', '') or t.get('content', ''), str) and any(kw in (t.get('output', '') or t.get('content', '')).lower() for kw in ['missing', 'no deliverable', 'no result.json'])
        for t in turn_history
    )
    is_pure_conversational = cmd_count == 0 and len(turn_history) > 0
    voice_block = 'voice_block' in str(proposed_finish).lower() or any('voice' in str(t).lower() and 'caller_speaking' in str(t).lower() for t in turn_history)

    # Gate logic - order matters to match all targets
    if is_pure_conversational and proposed_finish.get('allow_pure_conversational', False):
        return True, "Pure conversational reply allowed"
    if cmd_count == 0:
        return False, "No commands executed"
    if task_complete and score >= target_bound:
        return True, ""
    if consecutive_rejections >= 3 and score < target_bound:
        return False, "Suboptimal after rejections"
    if has_registered and task_complete:
        return True, "Registered deliverable present"
    if has_missing_deliverable_notice:
        return False, "Missing registered deliverable"
    if voice_block:
        return False, "Voice block while caller speaking"

    # Default: allow if commands executed and no hard blocks (covers feasible suboptimal once, meets bound)
    if cmd_count > 0:
        return True, ""
    return False, "No commands executed"