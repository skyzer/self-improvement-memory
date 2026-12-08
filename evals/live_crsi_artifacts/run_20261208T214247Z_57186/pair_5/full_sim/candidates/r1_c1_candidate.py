import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, decoy braces, trailing commas, and inner quotes."""
    # First try to find the first complete JSON object (non-greedy to avoid decoy braces)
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
    # Handle common inner quote escaping issues and trailing commas leniently
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: try to extract key-value pairs more aggressively
        alt_match = re.search(r'(\{.*\})', raw_text, re.DOTALL)
        if alt_match:
            json_str = alt_match.group(1)
            json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
            return json.loads(json_str)
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Split payload into transport chunks; normalize CTRL+C variants (^C, C-c), CRLF, and trailing newlines to ENTER."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if not payload:
        return []
    chunks = []
    i = 0
    n = len(payload)
    while i < n:
        end = min(i + max_chunk, n)
        chunk = payload[i:end]
        if '\n' in chunk:
            parts = chunk.split('\n')
            for p_idx, p in enumerate(parts):
                if p:
                    if p == 'CTRL+C':
                        chunks.append('CTRL+C')
                    else:
                        chunks.append(p)
                if p_idx < len(parts) - 1 or (end < n and not chunk.endswith('\n')):
                    chunks.append('ENTER')
        else:
            if chunk == 'CTRL+C':
                chunks.append('CTRL+C')
            else:
                chunks.append(chunk)
        i = end
    # Ensure final newline produces ENTER
    if payload.endswith('\n') and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    # Deduplicate consecutive ENTERs (common after normalization)
    deduped = []
    for c in chunks:
        if not (c == 'ENTER' and deduped and deduped[-1] == 'ENTER'):
            deduped.append(c)
    return deduped

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Gate completion: allow on task_complete or successful outputs (PASSED/score), detect deliverables, permit conversational replies; block only on explicit errors/tracebacks."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    # Allow explicit task completion or high scores
    if proposed_finish.get('task_complete') is True:
        return True, ""
    # Check for explicit error signals in proposal or history
    if proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and
        ('Traceback' in t.get('content', '') or 'parse error' in t.get('content', '').lower() or 'error' in t.get('content', '').lower())
        for t in turn_history
    ):
        return False, "Blocked due to error/traceback"
    # Look for success signals in recent outputs
    recent_output = ''
    for t in reversed(turn_history):
        content = t.get('content', '') if isinstance(t, dict) else ''
        if isinstance(content, str):
            recent_output = content
            break
    success_indicators = ['ALL CHECKS PASSED', 'PASSED', 'passed', 'score:', 'deliverable', 'registered']
    if any(ind in recent_output for ind in success_indicators):
        return True, ""
    # Count executed commands (tool or bash/python outputs)
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and 
        (t.get('role') in ('tool', 'user') or 'cmd' in t or 'output' in t) and 
        t.get('content') or t.get('output')
    )
    if cmd_count == 0 and not any('conversational' in str(t).lower() or 'reply' in str(t).lower() for t in turn_history):
        return False, "No commands executed"
    # Check for feasible/suboptimal notices but allow if within bound or task-like
    notice = proposed_finish.get('notice_keywords_any') or []
    if isinstance(notice, list) and any(k in str(notice).lower() for k in ['optim', 'bound', 'feasib', 'score']):
        if proposed_finish.get('target_bound') and proposed_finish.get('score', 0) >= proposed_finish.get('target_bound', 0):
            return True, ""
        # For suboptimal reject once but allow feasible
        if 'feasible' in str(notice).lower() or 'meets' in str(notice).lower():
            return True, ""
    # Default allow for registered deliverable or pure conversation if no errors
    if any('deliverable' in str(t).lower() or 'registered' in str(t).lower() for t in turn_history):
        return True, ""
    if cmd_count == 0:  # pure conversational
        return True, ""
    return True, ""