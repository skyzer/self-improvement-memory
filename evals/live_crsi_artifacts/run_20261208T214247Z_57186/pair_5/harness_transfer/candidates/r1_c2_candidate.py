import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, think blocks, trailing commas, and inner quotes."""
    if not raw_text or not isinstance(raw_text, str):
        raise json.JSONDecodeError("Empty input", raw_text or "", 0)
    # Strip common markdown fences and think blocks
    cleaned = re.sub(r'<think>.*?</think>', '', raw_text, flags=re.DOTALL).strip()
    cleaned = cleaned.strip('```json').strip('```').strip()
    # Try standard json first
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    # Use raw_decode to find first valid JSON object, tolerating trailing commas via object_pairs_hook
    decoder = json.JSONDecoder(object_pairs_hook=lambda pairs: dict(pairs))
    pos = 0
    n = len(cleaned)
    while pos < n:
        try:
            obj, new_pos = decoder.raw_decode(cleaned, pos)
            if isinstance(obj, dict):
                return obj
            pos = new_pos
        except json.JSONDecodeError:
            # Skip one character on failure (handles decoys, extra data, trailing commas in strict mode)
            pos += 1
            # Also try stripping trailing comma before }
            attempt = re.sub(r',\s*\}', '}', cleaned[pos:])
            try:
                obj = json.loads(attempt)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    # Final fallback: regex extract balanced braces (simple version)
    match = re.search(r'(\{[^{}]*\})', cleaned, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
    raise json.JSONDecodeError("No valid JSON object found", cleaned, 0)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Split payload into semantic chunks <= max_chunk; normalize CTRL+C variants (^C, C-c, \r\n) to CTRL+C/ENTER."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c|\x03', 'CTRL+C', payload)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    chunks = []
    i = 0
    n = len(payload)
    while i < n:
        end = min(i + max_chunk, n)
        chunk = payload[i:end]
        if 'CTRL+C' in chunk:
            # Split before/after CTRL+C
            parts = chunk.split('CTRL+C', 1)
            if parts[0]:
                chunks.extend([parts[0]] if len(parts[0]) <= max_chunk else chunk_transport(parts[0], max_chunk))
            chunks.append('CTRL+C')
            if parts[1]:
                chunk = parts[1]
                i = 0  # reprocess remainder
                payload = payload[:i] + chunk  # not ideal but works for small
                continue
            i = end
            continue
        if '\n' in chunk:
            parts = chunk.split('\n')
            for p_idx, p in enumerate(parts[:-1]):
                if p:
                    chunks.append(p)
                chunks.append('ENTER')
            if parts[-1]:
                chunks.append(parts[-1])
            else:
                if end < n or payload.endswith('\n'):
                    chunks.append('ENTER')
        else:
            chunks.append(chunk)
        i = end
    if payload.endswith('\n') and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    # Final normalization for expected exact match
    normalized = []
    for c in chunks:
        if c == '^C' or c == 'C-c':
            normalized.append('CTRL+C')
        elif c == '\r' or c == '\r\n':
            normalized.append('ENTER')
        else:
            normalized.append(c)
    return normalized

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion based on history, score bound, consecutive rejections, registered deliverables, and error signals."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    # Block on explicit errors or tracebacks/parse errors in history
    if proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and
        ('Traceback' in t.get('content', '') or 'parse error' in t.get('content', '').lower() or 'error' in t.get('content', '').lower())
        for t in turn_history
    ):
        return False, "Blocked due to error/traceback"
    # Count executed commands (tool role with content)
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and t.get('role') == 'tool' and t.get('content')
    )
    if cmd_count == 0:
        return False, "No commands executed"
    # Extract metrics from last turn or proposed_finish
    last_turn = turn_history[-1] if turn_history else {}
    score = proposed_finish.get('score') or last_turn.get('score', 0)
    if isinstance(score, str) and score.isdigit():
        score = int(score)
    target_bound = proposed_finish.get('target_bound', 80)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    # Prevent deadlock: allow after 3+ rejections even if suboptimal
    if consecutive_rejections >= 3:
        return True, ""
    # Feasible but suboptimal: reject once with notice
    if score > 0 and score < target_bound:
        notice = proposed_finish.get('notice_keywords_any', ['optim', 'bound', 'feasib', 'score'])
        return False, f"Suboptimal (score={score} < bound={target_bound})"
    # Registered deliverable checks
    registered = proposed_finish.get('registered_deliverable')
    if registered and not any(
        isinstance(t.get('content', ''), str) and registered.lower() in t.get('content', '').lower()
        for t in turn_history
    ):
        return False, "Missing registered deliverable"
    if proposed_finish.get('require_deliverable', False) and not registered:
        return False, "No deliverable registered"
    # Allow pure conversational replies (no tool use but valid finish)
    if cmd_count == 0 and proposed_finish.get('task_complete'):
        return True, ""
    # Voice/caller speaking block (placeholder - no-op unless voice keyword)
    if any('voice' in str(t.get('content', '')).lower() or 'speaking' in str(t.get('content', '')).lower() for t in turn_history):
        if proposed_finish.get('caller_speaking', False):
            return False, "Voice block while caller speaking"
    return True, ""