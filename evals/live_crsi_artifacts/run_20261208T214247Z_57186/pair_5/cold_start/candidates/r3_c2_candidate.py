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
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            # Robust escape for inner unescaped quotes inside string values only
            # Protect already escaped
            protected = re.sub(r'\\\\"', '__DBL_ESC__', json_str)
            protected = re.sub(r'\\"', '__ESCAPED_QUOTE__', protected)
            # Escape unescaped " that appear inside values (heuristic: after : or , but before structural)
            # Simpler safe approach: replace " not already escaped and not at key boundaries
            fixed = re.sub(r'(?<!\\)"(?=[^"]*"\s*[:,}])', '\\"', protected)
            fixed = fixed.replace('__ESCAPED_QUOTE__', '\\"').replace('__DBL_ESC__', '\\\\"')
            try:
                return json.loads(fixed)
            except json.JSONDecodeError:
                pass
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Final fallback: aggressive fix for inner quotes and trailing commas
        fixed = re.sub(r',\s*([}\]])', r'\1', text)
        fixed = re.sub(r':\s*"([^"]*?)(?<!\\)"([^"]*?)"', lambda m: ': "' + m.group(1).replace('"', '\\"') + m.group(2).replace('"', '\\"') + '"', fixed)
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
    task_complete = proposed_finish.get('task_complete', False)
    if not task_complete:
        return False, "not marked complete"
    # Check for error tracebacks in history
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn.get('output', ''))
            if any(err in out for err in ['Traceback', 'KeyError', 'Error', 'Exception']):
                return False, "error in history"
    # Extract notice and score
    notice = str(proposed_finish.get('notice', '')) + ' ' + str(proposed_finish.get('reason', ''))
    score_match = re.search(r'score[:\s]*(\d+)', notice, re.IGNORECASE)
    score = int(score_match.group(1)) if score_match else 0
    target_bound = proposed_finish.get('target_bound', 80)
    consec_rej = proposed_finish.get('consecutive_rejections', 0)
    # Suboptimal detection
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal', 'better', 'low']
    has_suboptimal_notice = any(kw.lower() in notice.lower() for kw in suboptimal_keywords)
    # Allow feasible suboptimal after 3 rejections if score meets bound (no deadlock at 3)
    if has_suboptimal_notice:
        if consec_rej >= 3 and score >= target_bound:
            return True, ""
        return False, "suboptimal completion"
    # Check consecutive rejections (allow if complete and no suboptimal)
    if consec_rej > 0:
        return False, "has rejections"
    # Registered deliverable check
    has_deliverable = False
    deliverable_keywords = ['result.json', 'deliverable', 'output file', 'saved', 'written', 'produced', 'passed']
    required_files = proposed_finish.get('required_files', [])
    for turn in turn_history:
        if not isinstance(turn, dict):
            continue
        cmd = str(turn.get('cmd', ''))
        out = str(turn.get('output', ''))
        written = turn.get('written_files', [])
        combined = (cmd + ' ' + out).lower()
        if any(kw in combined for kw in deliverable_keywords) or turn.get('exit_code') == 0 and any(p in out.lower() for p in ['pass', 'done', 'success']):
            has_deliverable = True
            break
        if written and any(f in required_files for f in written if isinstance(written, list) and isinstance(required_files, list)):
            has_deliverable = True
            break
    # Additional broad checks
    history_str = str(turn_history).lower()
    if any(kw in history_str for kw in ['file', 'json', 'result', 'deliverable']):
        has_deliverable = True
    if required_files and not has_deliverable:
        return False, "no deliverable"
    if not has_deliverable:
        return False, "no deliverable"
    # Pure conversational reply allowance (no cmd, just notice)
    has_cmd = any(isinstance(t, dict) and t.get('cmd') for t in turn_history)
    if not has_cmd and proposed_finish.get('notice'):
        return True, ""
    # Voice block while caller speaking
    voice_keywords = ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice']
    if any(kw in notice.lower() for kw in voice_keywords):
        return False, "voice block"
    return True, ""