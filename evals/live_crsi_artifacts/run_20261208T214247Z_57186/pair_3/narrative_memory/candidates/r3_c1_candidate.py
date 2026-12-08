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
    # Robust cleanup: remove trailing commas
    candidate = re.sub(r',\s*(?=\s*[}\]])', '', candidate)
    # Protect unescaped inner quotes inside string values only (not keys)
    candidate = re.sub(r'(?<!\\)"([^"]*?)(?<!\\)"(?=\s*[:,}])', r'\"\1\"', candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Fallback: strip think blocks and retry
        cleaned = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()
        obj_match2 = re.search(r'(\{.*\})', cleaned, re.DOTALL)
        if obj_match2:
            candidate2 = obj_match2.group(1).strip()
            candidate2 = re.sub(r',\s*(?=\s*[}\]])', '', candidate2)
            candidate2 = re.sub(r'(?<!\\)"([^"]*?)(?<!\\)"(?=\s*[:,}])', r'\"\1\"', candidate2)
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
    for turn in turn_history:
        if turn.get('parse_error'):
            return False, 'parse error detected'
        if turn.get('cmd'):
            has_cmd = True
        out = str(turn.get('output', ''))
        output_str += out + ' '
        if 'Traceback' in out or 'Error:' in out:
            return False, 'traceback detected'
    if not has_cmd and not proposed_finish.get('task_complete', False):
        return False, 'zero commands'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    # Combined notice scanning for missing deliverable, suboptimal, or voice blocks
    notice = str(proposed_finish.get('notice', '')) + ' ' + output_str
    lower_notice = notice.lower()
    # Missing deliverable: requires explicit missing+deliverable/file/result keywords
    missing_keywords = ['missing', 'deliverable', 'result.json', 'file', 'register']
    if ('missing' in lower_notice and any(kw in lower_notice for kw in ['deliverable', 'result.json', 'file'])):
        return False, 'missing registered deliverable'
    # Suboptimal: requires suboptimal/score + bound/score value < target_bound (no allow on feasible meets bound)
    suboptimal_keywords = ['suboptimal', 'optim', 'bound', 'feasib']
    score_match = re.search(r'score[:\s]*(\d+)', lower_notice)
    target_bound = proposed_finish.get('target_bound', 100)
    if (any(kw in lower_notice for kw in suboptimal_keywords) or
        (score_match and int(score_match.group(1)) < target_bound)):
        return False, 'suboptimal solution notice'
    # Voice block: requires caller_speaking or silence with voice/speak/turn
    voice_keywords = ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice']
    if (proposed_finish.get('caller_speaking') or 'silence' in lower_notice) and any(kw in lower_notice for kw in voice_keywords):
        return False, 'voice block while caller speaking'
    return True, ''