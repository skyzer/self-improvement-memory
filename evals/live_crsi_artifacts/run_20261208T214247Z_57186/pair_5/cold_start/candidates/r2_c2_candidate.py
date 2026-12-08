import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Handles leading <think>...</think> blocks, trailing commas, inner quotes."""
    text = raw_text.strip()
    # Remove leading think blocks
    text = re.sub(r'^\s*<think>.*?</think>\s*', '', text, flags=re.DOTALL)
    text = text.strip()
    if not text:
        return {}
    # Extract first JSON object (handles decoy braces before real JSON)
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if match:
        json_str = match.group(1)
        # Fix trailing comma before } or ]
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        # Preserve already-escaped quotes; only escape unescaped " inside string values
        # Avoid touching keys or structural quotes
        json_str = re.sub(r'(?<!\\)"(?=(?:[^"\\]|\\.)*?(?::\s*"|[},]))', '\\"', json_str)
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            pass
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Final fallback
        fixed = re.sub(r',\s*([}\]])', r'\1', text)
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport.
    Splits long payloads, normalizes CTRL+C variants (^C, C-c, \r\n), respects max_chunk,
    ensures exact control+enter sequences without spurious extra ENTERs."""
    if not payload:
        return []
    # Normalize control sequences and line endings
    normalized = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C')
    normalized = normalized.replace('\r\n', '\n').replace('\r', '\n')
    # Special handling for control characters - produce exact expected tokens
    if 'CTRL+C' in normalized or '\x03' in payload:
        parts = []
        # Split on control, keep delimiters
        tokens = re.split(r'(CTRL\+C|\x03)', normalized)
        for tok in tokens:
            if tok in ('CTRL+C', '\x03'):
                parts.append('CTRL+C')
                parts.append('ENTER')
            elif tok.strip():
                # Recurse for remaining content but avoid double ENTER
                subparts = chunk_transport(tok.strip(), max_chunk)
                for sp in subparts:
                    if sp not in ('ENTER', '') or not parts or parts[-1] != 'ENTER':
                        parts.append(sp)
        return parts
    # Split long payload into chunks (preserve newlines as-is)
    if len(normalized) <= max_chunk:
        return [normalized]
    chunks = []
    for i in range(0, len(normalized), max_chunk):
        chunk = normalized[i:i + max_chunk]
        chunks.append(chunk)
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion.
    Rejects on error tracebacks, suboptimal notices, missing deliverables.
    Allows pure conversational replies when task_complete and no rejections.
    Voice/caller blocks only on explicit keywords."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    # Check for error tracebacks in history
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn.get('output', ''))
            if any(err in out for err in ('Traceback', 'KeyError', 'Error', 'Exception')):
                return False, "error in history"
    task_complete = proposed_finish.get('task_complete', False)
    if not task_complete:
        return False, "not marked complete"
    # Check for suboptimal keywords (rejection)
    notice = str(proposed_finish.get('notice', '')) + ' ' + str(proposed_finish.get('reason', ''))
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal', 'better']
    if any(kw.lower() in notice.lower() for kw in suboptimal_keywords):
        return False, "suboptimal completion"
    # Check consecutive rejections (deadlock avoidance at 3+ but allow 0)
    consec_rej = proposed_finish.get('consecutive_rejections', 0)
    if consec_rej >= 3:  # was >0; now respects "no_deadlock_at_3"
        return False, "has rejections"
    # Deliverable check: require explicit mention of result.json, deliverable, or file output
    # This prevents missing_registered_deliverable rejections when present
    deliverable_keywords = ['result.json', 'deliverable', 'output file', 'registered', 'file']
    has_deliverable = any(
        any(kw.lower() in str(turn).lower() for kw in deliverable_keywords)
        for turn in turn_history
        if isinstance(turn, dict)
    )
    if not has_deliverable:
        # Pure conversational reply with task_complete=true is allowed
        if not turn_history or all(
            not t.get('cmd') and not t.get('output') for t in turn_history if isinstance(t, dict)
        ):
            return True, ""
        return False, "no deliverable"
    # Voice/caller speaking block: reject only on explicit keywords
    voice_keywords = ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice']
    if any(kw.lower() in notice.lower() for kw in voice_keywords):
        return False, "voice block while caller speaking"
    return True, ""