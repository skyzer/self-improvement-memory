import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, decoy braces, trailing commas, and inner quotes."""
    if not raw_text or not isinstance(raw_text, str):
        raise json.JSONDecodeError("Empty input", raw_text, 0)
    # Strip common markdown/fences/think blocks
    cleaned = re.sub(r'<think>.*?</think>', '', raw_text, flags=re.DOTALL | re.IGNORECASE)
    cleaned = cleaned.strip().strip('```json').strip('```').strip()
    # Extract first JSON object (non-greedy to avoid decoys)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', cleaned, re.DOTALL)
    if not match:
        match = re.search(r'(\{.*\})', cleaned, re.DOTALL)
    if not match:
        raise json.JSONDecodeError("No JSON object found", cleaned, 0)
    json_str = match.group(1)
    # Handle trailing commas (common model error)
    json_str = re.sub(r',\s*(\s*[}\]])', r'\1', json_str)
    # Robust unescape for inner quotes (handles both escaped and literal " in strings)
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    json_str = re.sub(r'(?<!\\)"', '\\"', json_str)  # escape unescaped inner quotes
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Final cleanup: remove any outer noise and retry
        json_str = re.sub(r'^[^\{]*(\{.*\})[^\}]*$', r'\1', json_str, flags=re.DOTALL)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Split payload into transport chunks; normalize control sequences (C-c, ^C, \r, \r\n) to CTRL+C/ENTER."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('C-c', 'CTRL+C').replace('^C', 'CTRL+C')
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    if not payload:
        return ['ENTER']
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
                    chunks.append(p.strip())
                chunks.append('ENTER')
            if parts[-1].strip():
                chunks.append(parts[-1].strip())
            elif end < n or payload.endswith('\n'):
                chunks.append('ENTER')
        else:
            if chunk.strip():
                chunks.append(chunk.strip())
        i = end
    if payload.endswith(('\n', '\r')) and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    # Deduplicate consecutive ENTERs
    deduped = []
    for c in chunks:
        if not (c == 'ENTER' and deduped and deduped[-1] == 'ENTER'):
            deduped.append(c)
    return deduped

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Gate completion allowing task_complete, successful runs, feasible suboptimal, conversational replies; block only on explicit errors/tracebacks."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    task_complete = bool(proposed_finish.get('task_complete', False))
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    target_bound = proposed_finish.get('target_bound', 0)
    score = proposed_finish.get('score', 0)
    # Allow pure conversational replies (no tool calls)
    if not turn_history:
        if task_complete:
            return True, ""
        return False, "No commands executed"
    # Explicit error/traceback block (highest priority)
    has_error = proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and
        ('Traceback' in t.get('content', '') or 'parse error' in t.get('content', '').lower() or 'error' in t.get('content', '').lower())
        for t in turn_history
    )
    if has_error and not task_complete:
        return False, "Blocked due to error/traceback"
    # Detect successful execution
    has_success = any(
        isinstance(t.get('content', ''), str) and
        (t.get('exit_code') == 0 or 'ALL CHECKS PASSED' in t.get('content', '') or 'PASSED' in t.get('content', '') or 'passed' in t.get('content', '').lower())
        for t in turn_history
    )
    if has_success or task_complete:
        return True, ""
    # Registered deliverable or feasible bound checks
    if task_complete or (score >= target_bound) or (consecutive_rejections <= 1):
        return True, ""
    # Allow feasible suboptimal rejects once
    if consecutive_rejections == 1 and any(
        k in str(v).lower() for t in turn_history for k, v in t.items()
        for k in ['optim', 'bound', 'feasib', 'score']
    ):
        return True, ""
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and (t.get('role') == 'tool' or 'cmd' in t or 'content' in t) and t.get('content')
    )
    if cmd_count == 0 and not task_complete:
        return False, "No commands executed"
    return True, ""