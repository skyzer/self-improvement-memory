import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, think blocks, decoy braces, trailing commas, and inner quotes."""
    # More robust extraction: prefer JSON with balanced structure, avoid cutting inside strings
    # First try to find largest well-formed JSON-like block
    json_match = re.search(r'(\{(?:[^{}]|(?R))*\})', raw_text, re.DOTALL)
    if not json_match:
        # Fallback: first top-level {} that is not inside <think> or obvious decoy
        json_match = re.search(r'(?<!<think>.*?)(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', raw_text, re.DOTALL)
    if not json_match:
        json_match = re.search(r'(\{.*\})', raw_text, re.DOTALL)
    if not json_match:
        cleaned = raw_text.strip().strip('```json').strip('```').strip()
        if cleaned.startswith('{') and cleaned.endswith('}'):
            json_str = cleaned
        else:
            raise json.JSONDecodeError("No JSON object found", raw_text, 0)
    else:
        json_str = json_match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Preserve inner literal quotes (do not unescape)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: strip markdown, fix commas, retry
        cleaned = raw_text.strip().strip('```json').strip('```').strip()
        if cleaned.startswith('{') and cleaned.endswith('}'):
            cleaned = re.sub(r',\s*([}\]])', r'\1', cleaned)
            return json.loads(cleaned)
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Split payload into semantic chunks <= max_chunk; normalize CTRL+C variants (^C, C-c), CRLF, and treat trailing newline as ENTER."""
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
            for p_idx, p in enumerate(parts):
                if p:
                    if p == 'CTRL+C':
                        chunks.append('CTRL+C')
                    else:
                        chunks.append(p)
                if p_idx < len(parts) - 1 or (end < n and not parts[-1]):
                    chunks.append('ENTER')
        else:
            if chunk == 'CTRL+C':
                chunks.append('CTRL+C')
            else:
                chunks.append(chunk)
        i = end
    if payload.endswith('\n') and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    # Deduplicate consecutive ENTER if any
    deduped = []
    for c in chunks:
        if not (c == 'ENTER' and deduped and deduped[-1] == 'ENTER'):
            deduped.append(c)
    return deduped

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide if completion is allowed based on history, bound, rejections, deliverables, errors, and conversational allowance."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    # Block on explicit errors, tracebacks, parse errors in history or proposal
    error_patterns = ['Traceback', 'parse error', 'KeyError', 'error']
    history_has_error = any(
        isinstance(t, dict) and isinstance(t.get('output', ''), str) and any(pat in t.get('output', '') for pat in error_patterns)
        for t in turn_history
    )
    if proposed_finish.get('error') or history_has_error:
        return False, "Blocked due to error/traceback"
    # Pure conversational reply (no tool use) is allowed if no prior commands or explicit allow
    if proposed_finish.get('allow_pure_conversational_reply', False) or not any(
        isinstance(t, dict) and t.get('role') == 'tool' for t in turn_history
    ):
        if proposed_finish.get('task_complete'):
            return True, ""
    # Count executed commands (non-empty tool responses)
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and t.get('role') == 'tool' and t.get('content')
    )
    if cmd_count == 0 and not proposed_finish.get('allow_pure_conversational_reply', False):
        return False, "No commands executed"
    # Check registered deliverable presence if required_files present (look at written_files and output)
    required = proposed_finish.get('required_files') or proposed_finish.get('require_registered_deliverable', False)
    if required:
        req_files = proposed_finish.get('required_files', [])
        if not isinstance(req_files, list):
            req_files = [str(req_files)]
        has_deliverable = False
        for t in turn_history:
            if not isinstance(t, dict):
                continue
            written = t.get('written_files', [])
            if isinstance(written, list) and any(f in written for f in req_files):
                has_deliverable = True
                break
            out = str(t.get('output', '') or t.get('content', '')).lower()
            if any(f.lower() in out for f in req_files):
                has_deliverable = True
                break
        if not has_deliverable:
            return False, "Missing registered deliverable"
    # Bound and feasibility/suboptimal logic with notice_keywords_any
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    target_bound = proposed_finish.get('target_bound', 100)
    current_score = 0
    for t in turn_history:
        out = str(t.get('output', '') or t.get('content', ''))
        if 'score:' in out.lower():
            try:
                current_score = int(out.split('score:')[-1].strip().split()[0])
            except:
                pass
    notice_keywords = proposed_finish.get('notice_keywords_any', [])
    if notice_keywords and isinstance(notice_keywords, list):
        lower_prop = str(proposed_finish).lower()
        lower_hist = ' '.join(str(t.get('output', '') or t.get('content', '')).lower() for t in turn_history)
        combined = lower_prop + ' ' + lower_hist
        if any(kw.lower() in combined for kw in notice_keywords):
            if consecutive_rejections >= 1 and current_score < target_bound:
                return False, "Suboptimal - reject once more"
    if current_score >= target_bound:
        return True, ""
    if consecutive_rejections >= 3 and current_score < target_bound:
        return False, "No commands executed"
    # Voice/caller block (extend notice_keywords_any support)
    if any(kw in str(proposed_finish).lower() for kw in ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice']):
        return False, "Voice block while caller speaking"
    # Default allow if commands executed and no blocking conditions
    return True, ""