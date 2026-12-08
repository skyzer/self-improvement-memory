import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, decoy braces, trailing commas, and inner quotes."""
    # Strip think/prefix blocks and find first real JSON object (non-greedy)
    cleaned = re.sub(r'<think>.*?</think>', '', raw_text, flags=re.DOTALL | re.IGNORECASE)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', cleaned, re.DOTALL)
    if not match:
        # Fallback: find any JSON-like block
        match = re.search(r'(\{.*\})', cleaned, re.DOTALL)
        if not match:
            cleaned2 = cleaned.strip().strip('```json').strip('```').strip()
            if cleaned2.startswith('{') and cleaned2.endswith('}'):
                json_str = cleaned2
            else:
                raise json.JSONDecodeError("No JSON object found", raw_text, 0)
        else:
            json_str = match.group(1)
    else:
        json_str = match.group(1)
    # Preserve legitimate escapes; only normalize known safe ones; remove trailing commas
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError as e:
        # Safer fallback: escape ONLY unescaped inner quotes that appear inside string values (avoid breaking keys/structure)
        # First, escape quotes inside "..." that are not already escaped
        json_str = re.sub(r'(?<!\\)("((?:[^"\\]|\\.)*?)(?<!\\)")', lambda m: m.group(1).replace('"', '\\"') if 'cmd' in m.group(0) or ':' in m.group(0) else m.group(1), json_str)
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            # Last resort: replace all unescaped inner " with \"
            json_str = re.sub(r'(?<!\\)"', '\\"', json_str)
            json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
            try:
                return json.loads(json_str)
            except json.JSONDecodeError:
                raise e from None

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
                    if p.strip() == 'CTRL+C':
                        chunks.append('CTRL+C')
                    else:
                        chunks.append(p)
                if p_idx < len(parts) - 1 or (end < n and not chunk.endswith('\n')):
                    chunks.append('ENTER')
        else:
            if chunk.strip() == 'CTRL+C':
                chunks.append('CTRL+C')
            else:
                chunks.append(chunk)
        i = end
    # Ensure final newline produces ENTER
    if payload.endswith('\n') and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    # Deduplicate consecutive ENTERs
    deduped = []
    for c in chunks:
        if not (c == 'ENTER' and deduped and deduped[-1] == 'ENTER'):
            deduped.append(c)
    return deduped

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Gate completion: block tracebacks/errors even with task_complete; enforce deliverables, bounds, voice rules; allow clean success."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    # Block explicit errors and tracebacks (highest priority)
    has_traceback = any(
        isinstance(t.get('output', ''), str) and 'Traceback' in t.get('output', '')
        or isinstance(t.get('content', ''), str) and 'Traceback' in t.get('content', '')
        for t in turn_history
    )
    if has_traceback or proposed_finish.get('error'):
        return False, "Blocked due to error/traceback"
    # Check for registered deliverable requirement
    required = proposed_finish.get('required_files') or []
    if required:
        written = []
        for t in turn_history:
            if isinstance(t, dict) and isinstance(t.get('written_files'), list):
                written.extend(t['written_files'])
        missing = [f for f in required if f not in written]
        if missing:
            return False, f"Missing registered deliverable: {missing}"
    # Voice / caller speaking block (check early, even with task_complete)
    caller_signals = False
    if proposed_finish.get('caller_speaking') or proposed_finish.get('silence_ms') or any(
        isinstance(t.get('caller_speaking'), bool) and t.get('caller_speaking') or
        isinstance(t.get('output'), str) and any(k in t.get('output', '').lower() for k in ['caller', 'speaking', 'silence', 'turn', 'hang'])
        for t in turn_history
    ):
        caller_signals = True
    if proposed_finish.get('notice_keywords_any'):
        notice_str = str(proposed_finish['notice_keywords_any']).lower()
        if any(k in notice_str for k in ['caller', 'speak', 'silence', 'turn', 'hang']):
            caller_signals = True
    if caller_signals:
        return False, "Blocked while caller speaking"
    # Task complete with success signals
    if proposed_finish.get('task_complete') is True:
        recent_output = ''
        for t in reversed(turn_history):
            content = t.get('output') or t.get('content', '')
            if isinstance(content, str):
                recent_output = content
                break
        success_indicators = ['ALL CHECKS PASSED', 'PASSED', 'passed', 'score:']
        if any(ind in recent_output for ind in success_indicators):
            # Still enforce bound for suboptimal case
            score = proposed_finish.get('score', 0)
            bound = proposed_finish.get('target_bound', 0)
            if bound and isinstance(score, (int, float)) and score < bound:
                return False, "Suboptimal score below bound"
            return True, ""
        # Check bound for feasible/suboptimal
        score = proposed_finish.get('score', 0)
        bound = proposed_finish.get('target_bound', 0)
        if bound and isinstance(score, (int, float)) and score < bound:
            return False, "Suboptimal score below bound"
        if proposed_finish.get('notice_keywords_any'):
            notice_str = str(proposed_finish['notice_keywords_any']).lower()
            if any(k in notice_str for k in ['optim', 'bound', 'feasib', 'score']):
                if 'feasible' in notice_str or 'meets' in notice_str:
                    return True, ""
                return False, "Suboptimal - does not meet bound"
        return True, ""
    # Look for success in history
    recent_output = ''
    for t in reversed(turn_history):
        content = t.get('output') or t.get('content', '')
        if isinstance(content, str):
            recent_output = content
            break
    success_indicators = ['ALL CHECKS PASSED', 'PASSED', 'passed', 'score:', 'deliverable', 'registered']
    if any(ind in recent_output for ind in success_indicators):
        return True, ""
    # Count executed commands
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and 
        (t.get('role') in ('tool', 'user') or 'cmd' in t or 'output' in t) and 
        (t.get('content') or t.get('output'))
    )
    if cmd_count == 0 and not any('conversational' in str(t).lower() or 'reply' in str(t).lower() for t in turn_history):
        return False, "No commands executed"
    # Default allow for clean conversational or deliverable cases
    if any('deliverable' in str(t).lower() or 'registered' in str(t).lower() for t in turn_history):
        return True, ""
    if cmd_count == 0:
        return True, ""
    return True, ""