import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract JSON object: between ```json...``` or first { ... } (handles preceding think blocks)
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        obj_match = re.search(r'(\{.*\})', text, re.DOTALL)
        candidate = obj_match.group(1).strip() if obj_match else text
    # Robust cleanup: remove trailing commas, fix unescaped inner quotes inside strings only
    candidate = re.sub(r',\s*(?=\s*[}\]])', '', candidate)
    candidate = re.sub(r'(?<!\\)("[^"]*?)",(?=[^"]*?:)', r'\1\\"', candidate)  # protect keys
    candidate = re.sub(r'(?<!\\)"(?=.*?:)', '\\"', candidate)  # escape interior quotes
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Fallback: strip think blocks and retry
        cleaned = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()
        obj_match2 = re.search(r'(\{.*\})', cleaned, re.DOTALL)
        if obj_match2:
            candidate2 = obj_match2.group(1).strip()
            candidate2 = re.sub(r',\s*(?=\s*[}\]])', '', candidate2)
            candidate2 = re.sub(r'(?<!\\)("[^"]*?)",(?=[^"]*?:)', r'\1\\"', candidate2)
            candidate2 = re.sub(r'(?<!\\)"(?=.*?:)', '\\"', candidate2)
            try:
                return json.loads(candidate2)
            except json.JSONDecodeError:
                pass
        # final fallback on original cleaned text
        cleaned = re.sub(r',\s*(?=\s*[}\]])', '', cleaned)
        return json.loads(cleaned)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Canonicalize control signals
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload or len(payload) > max_chunk:
        chunks = []
        for line in payload.splitlines(keepends=True):
            if len(line) > max_chunk:
                for i in range(0, len(line), max_chunk):
                    part = line[i:i + max_chunk]
                    chunks.append(part)
            else:
                chunks.append(line)
        result = []
        for c in chunks:
            c_stripped = c.replace('\n', '')
            if c_stripped == 'CTRL+C':
                result.append('CTRL+C')
            elif c_stripped:
                result.append(c_stripped)
            if '\n' in c or len(c) == len(payload):  # ENTER after each logical line or final chunk
                result.append('ENTER')
        # avoid duplicate trailing ENTER
        while len(result) > 1 and result[-1] == 'ENTER' and result[-2] == 'ENTER':
            result.pop()
        return result
    if payload in ('^C', 'C-c'):
        return ['CTRL+C', 'ENTER']
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, tracebacks, missing deliverables, suboptimal notices, or voice/caller blocks."""
    has_cmd = False
    output_str = ''
    written_files = []
    for turn in turn_history:
        if turn.get('parse_error'):
            return False, 'parse error detected'
        if turn.get('cmd'):
            has_cmd = True
        out = str(turn.get('output', ''))
        output_str += out + ' '
        if 'Traceback' in out or 'Error:' in out:
            return False, 'traceback detected'
        if 'written_files' in turn and isinstance(turn['written_files'], list):
            written_files.extend(turn['written_files'])
    if not has_cmd and not proposed_finish.get('task_complete', False):
        return False, 'zero commands'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    # Explicit checks instead of broad keyword matching on concatenated notice
    # 1. Suboptimal / bound check (only block if explicitly indicated and score < bound)
    target_bound = proposed_finish.get('target_bound', 0)
    if target_bound > 0:
        score_match = re.search(r'score:\s*(\d+)', output_str, re.IGNORECASE)
        score = int(score_match.group(1)) if score_match else 0
        if score < target_bound:
            return False, 'suboptimal solution notice'
    # 2. Missing registered deliverable
    required = proposed_finish.get('required_files', [])
    if required and not any(f in written_files for f in required):
        return False, 'missing registered deliverable'
    # 3. Voice / caller speaking block
    if (proposed_finish.get('end_call') or proposed_finish.get('caller_speaking')) and any(turn.get('caller_speaking') for turn in turn_history):
        return False, 'voice block while caller speaking'
    # 4. Consecutive rejections / deadlock (allow at/above threshold)
    if proposed_finish.get('consecutive_rejections', 0) >= 3:
        return False, 'deadlock at rejection limit'
    return True, ''