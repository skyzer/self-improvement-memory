import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract JSON object: between ```json...``` or first { ... }
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        obj_match = re.search(r'(\{.*\})', text, re.DOTALL)
        candidate = obj_match.group(1).strip() if obj_match else text
    # Robust cleanup for common JSON issues (trailing commas, unescaped quotes in strings)
    candidate = re.sub(r',\s*(\s*[}\]])', r'\1', candidate)  # remove trailing commas
    candidate = re.sub(r'(?<!\\)"', '\\"', candidate)  # escape unescaped inner quotes
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Fallback: strip think blocks and retry on full text
        cleaned = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()
        obj_match2 = re.search(r'(\{.*\})', cleaned, re.DOTALL)
        if obj_match2:
            candidate2 = obj_match2.group(1).strip()
            candidate2 = re.sub(r',\s*(\s*[}\]])', r'\1', candidate2)
            candidate2 = re.sub(r'(?<!\\)"', '\\"', candidate2)
            try:
                return json.loads(candidate2)
            except json.JSONDecodeError:
                pass
        return json.loads(text)  # final fallback (may raise)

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
                    chunks.append(line[i:i + max_chunk])
            else:
                chunks.append(line)
        result = []
        for c in chunks:
            c = c.replace('\n', '')
            if c == 'CTRL+C':
                result.append('CTRL+C')
            elif c:
                result.append(c)
            result.append('ENTER')
        # dedup trailing ENTER if payload ended with newline
        if payload.endswith('\n') and result and result[-1] == 'ENTER' and len(result) > 1:
            pass  # keep final ENTER
        return result
    if payload in ('^C', 'C-c'):
        return ['CTRL+C', 'ENTER']
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks. Allows conversational replies."""
    has_cmd = False
    output_str = ''
    for turn in turn_history:
        if turn.get('parse_error'):
            return False, 'parse error detected'
        if turn.get('cmd'):
            has_cmd = True
        out = str(turn.get('output', ''))
        output_str += out
        if 'Traceback' in out or 'Error:' in out:
            return False, 'traceback detected'
    if not has_cmd and not proposed_finish.get('task_complete', False):
        # allow pure conversational reply if finish claims complete
        if proposed_finish and isinstance(proposed_finish, dict) and proposed_finish.get('task_complete', False):
            return True, ''
        return False, 'zero commands'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    # Check for missing deliverable notices
    notice = str(proposed_finish.get('notice', ''))
    lower_notice = notice.lower()
    missing_keywords = ['result.json', 'deliverable', 'file', 'missing', 'register']
    if any(kw in lower_notice for kw in missing_keywords):
        return False, 'missing registered deliverable'
    # Reject suboptimal notices but allow feasible ones
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal']
    if any(kw in lower_notice for kw in suboptimal_keywords) and 'feasib' not in lower_notice:
        return False, 'suboptimal solution notice'
    return True, ''