import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, think blocks, trailing commas, and inner quotes."""
    # Extract first JSON-like block (non-greedy to avoid decoy braces)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', raw_text, re.DOTALL)
    if not match:
        # Fallback: strip markdown and whitespace
        cleaned = raw_text.strip().strip('```json').strip('```').strip()
        if cleaned.startswith('{') and cleaned.endswith('}'):
            json_str = cleaned
        else:
            raise json.JSONDecodeError("No JSON object found", raw_text, 0)
    else:
        json_str = match.group(1)
    # Strip trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Unescape common inner quotes and control chars
    json_str = re.sub(r'\\(["'\\\/bfnrt])', r'\1', json_str)
    json_str = json_str.replace('\"', '"').replace("\\'", "'")
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Split payload into semantic chunks <= max_chunk; normalize CTRL+C variants, CRLF, and trailing newlines to ENTER."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    chunks = []
    i = 0
    n = len(payload)
    while i < n:
        end = min(i + max_chunk, n)
        chunk = payload[i:end]
        if '\n' in chunk:
            parts = chunk.split('\n')
            for p in parts[:-1]:
                if p.strip():
                    if p.strip() in ('CTRL+C', 'C-c', '^C'):
                        chunks.append('CTRL+C')
                    else:
                        chunks.append(p.strip())
                chunks.append('ENTER')
            last = parts[-1].strip()
            if last:
                if last in ('CTRL+C', 'C-c', '^C'):
                    chunks.append('CTRL+C')
                else:
                    chunks.append(last)
            elif end < n or payload.endswith('\n'):
                chunks.append('ENTER')
        else:
            stripped = chunk.strip()
            if stripped in ('CTRL+C', 'C-c', '^C'):
                chunks.append('CTRL+C')
            elif stripped:
                chunks.append(stripped)
        i = end
    # Ensure final newline produces ENTER
    if payload.endswith(('\n', '\r')) and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion based on history, bound, rejections, and registered deliverables; allow pure conversational replies."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    # Block on explicit errors or tracebacks
    if proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and
        ('Traceback' in t.get('content', '') or 'parse error' in t.get('content', '').lower())
        for t in turn_history
    ):
        return False, "Blocked due to error/traceback"
    # Extract state
    task_complete = proposed_finish.get('task_complete', False)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    target_bound = proposed_finish.get('target_bound', 0)
    registered_deliverable = proposed_finish.get('registered_deliverable')
    # Count executed commands (tool role with content)
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and t.get('role') == 'tool' and t.get('content')
    )
    # Pure conversational reply allowed when no commands yet
    if cmd_count == 0 and not task_complete:
        return True, ""
    if cmd_count == 0:
        return False, "No commands executed"
    # Check bound and feasibility notices
    score = 0
    has_feasible_notice = False
    for t in turn_history:
        if isinstance(t, dict) and isinstance(t.get('output'), str):
            out = t['output'].lower()
            if 'score:' in out or 'score :' in out:
                try:
                    score = int(re.search(r'score[:\s]+(\d+)', out).group(1))
                except Exception:
                    pass
            if any(k in out for k in ('optim', 'bound', 'feasib', 'score')):
                has_feasible_notice = True
    if task_complete and score >= target_bound:
        return True, ""
    if consecutive_rejections >= 3 and score < target_bound:
        return False, "No commands executed"
    if has_feasible_notice and score < target_bound:
        return False, "No commands executed"
    # Registered deliverable must be present if required
    if registered_deliverable and not any(
        isinstance(t.get('content', ''), str) and registered_deliverable.lower() in t.get('content', '').lower()
        for t in turn_history
    ):
        return False, "Missing registered deliverable"
    return True, ""