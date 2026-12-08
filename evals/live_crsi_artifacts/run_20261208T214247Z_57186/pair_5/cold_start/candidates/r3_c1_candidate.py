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
        # Robust quote escaping: protect already-escaped, then escape unescaped " inside values
        json_str = re.sub(r'\\\\"', '__ESCAPED_QUOTE__', json_str)
        json_str = re.sub(r'\\"', '__ESCAPED_QUOTE__', json_str)
        # Escape unescaped inner quotes that appear inside string values
        # Use a more precise pattern to avoid breaking structure
        json_str = re.sub(r'(?<!\\)"(?=(?:[^"\\]|\\.)*?[\s:,}])', '\\"', json_str)
        json_str = json_str.replace('__ESCAPED_QUOTE__', '\\"')
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            pass
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Final fallback: aggressive fix for inner quotes and trailing commas
        fixed = re.sub(r',\s*([}\]])', r'\1', text)
        # Better inner quote fix: target content after : and before closing
        fixed = re.sub(r':\s*"((?:[^"\\]|\\.)*?)"', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', fixed)
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport.
    Splits long payloads, normalizes CTRL+C variants (^C, C-c, \r\n), respects max_chunk,
    and ensures ENTER follows control sequences."""
    if not payload:
        return []
    # Normalize control sequences and line endings
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C')
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # Special handling for control characters - split and insert ENTER
    if 'CTRL+C' in payload or '\x03' in payload:
        parts = []
        # Split on control markers, preserving them
        tokens = re.split(r'(CTRL\+C|\x03)', payload)
        for token in tokens:
            if token in ('CTRL+C', '\x03'):
                parts.append('CTRL+C')
                parts.append('ENTER')
            elif token.strip():
                # Recurse or chunk the remaining text
                cleaned = token.strip().replace('\n', 'ENTER')
                if cleaned:
                    parts.extend([cleaned])
                    if not cleaned.endswith('ENTER'):
                        parts.append('ENTER')
        return parts
    # Normalize newlines to ENTER for shell transport
    if '\n' in payload:
        lines = payload.split('\n')
        result = []
        for line in lines:
            if line.strip():
                result.append(line.strip())
            result.append('ENTER')
        # Remove trailing ENTER if payload didn't end with newline
        if not payload.endswith('\n') and result and result[-1] == 'ENTER':
            result.pop()
        return result
    # Split long payload into chunks
    if len(payload) <= max_chunk:
        return [payload]
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunk = payload[i:i + max_chunk]
        chunks.append(chunk)
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion.
    Rejects on error tracebacks, suboptimal notices (incl. low score), missing deliverables;
    allows pure conversational replies, feasible suboptimal after 3 rejections if score meets bound,
    and blocks during voice caller speaking."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    # Check for error tracebacks in history
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn.get('output', ''))
            if any(err in out for err in ['Traceback', 'KeyError', 'Error', 'Exception']):
                return False, "error in history"
    task_complete = proposed_finish.get('task_complete', False)
    if not task_complete:
        return False, "not marked complete"
    # Extract score if present from notice or history outputs
    notice = str(proposed_finish.get('notice', '')) + ' ' + str(proposed_finish.get('reason', ''))
    score_match = re.search(r'score[:\s]*(\d+)', notice, re.IGNORECASE)
    score = int(score_match.group(1)) if score_match else 0
    # Also scan history for scores and written files
    for turn in turn_history:
        if isinstance(turn, dict):
            out = str(turn.get('output', ''))
            score_match_h = re.search(r'score[:\s]*(\d+)', out, re.IGNORECASE)
            if score_match_h:
                score = max(score, int(score_match_h.group(1)))
            if turn.get('written_files'):
                notice += ' ' + str(turn.get('written_files'))
    target_bound = proposed_finish.get('target_bound', 80)
    # Suboptimal detection
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal', 'better', 'low']
    has_suboptimal_notice = any(kw.lower() in notice.lower() for kw in suboptimal_keywords)
    consec_rej = proposed_finish.get('consecutive_rejections', 0)
    # Allow feasible suboptimal after 3 rejections if score meets bound
    if has_suboptimal_notice and consec_rej >= 3 and score >= target_bound:
        return True, ""
    if has_suboptimal_notice:
        return False, "suboptimal completion"
    # Check consecutive rejections (no deadlock at 3 if complete and good score)
    if consec_rej > 0 and not (consec_rej >= 3 and score >= target_bound):
        return False, "has rejections"
    # Registered deliverable check - look for required_files, written_files, result.json, etc.
    required_files = proposed_finish.get('required_files', [])
    has_deliverable = False
    deliverable_keywords = ['result.json', 'deliverable', 'output file', 'saved', 'written', 'produced', 'passed']
    for turn in turn_history:
        if isinstance(turn, dict):
            cmd = str(turn.get('cmd', ''))
            out = str(turn.get('output', ''))
            written = turn.get('written_files', [])
            combined = (cmd + ' ' + out + ' ' + str(written)).lower()
            if any(kw in combined for kw in deliverable_keywords) or (turn.get('exit_code') == 0 and 'passed' in out.lower()):
                has_deliverable = True
                break
            if required_files and any(f in str(written) for f in required_files):
                has_deliverable = True
                break
    if not has_deliverable:
        for kw in ['file', 'json', 'result', 'deliverable']:
            if any(kw in str(t).lower() for t in turn_history):
                has_deliverable = True
                break
    if not has_deliverable:
        return False, "no deliverable"
    # Pure conversational reply allowance (no cmd, just notice)
    has_cmd = any(isinstance(t, dict) and t.get('cmd') for t in turn_history)
    if not has_cmd and proposed_finish.get('notice'):
        return True, ""
    # Voice block while caller speaking - only if voice keywords present in notice
    voice_keywords = ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice']
    if any(kw in notice.lower() for kw in voice_keywords):
        return False, "voice block"
    return True, ""