import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Strip <think>...</think> blocks
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()
    # Extract JSON: code fences, then largest {} block
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        # Find the last well-bracketed JSON object to avoid decoys
        obj_matches = list(re.finditer(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL))
        candidate = obj_matches[-1].group(1).strip() if obj_matches else text
    # Lenient JSON: remove trailing commas
    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Final fallback on original stripped text
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # Last resort: fix unescaped quotes inside cmd strings by properly escaping them
            # Match : "content with "inner" quotes" and re-quote
            fixed = re.sub(
                r'("(?:cmd|command|args?)":\s*)"((?:[^"\\]|\\.)*?)"(?=\s*[,}])',
                lambda m: m.group(1) + json.dumps(m.group(2)),
                text
            )
            try:
                return json.loads(fixed)
            except json.JSONDecodeError:
                # Ultimate fallback: return empty dict to avoid crash
                return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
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
            c = c.replace('\r', '')
            if c.endswith('\n'):
                result.append(c[:-1])
                result.append('ENTER')
            else:
                result.append(c)
        return result
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks."""
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'

    for turn in turn_history:
        if turn.get('parse_error'):
            return False, 'parse error detected'
        out = str(turn.get('output', ''))
        if 'Traceback' in out or 'Error:' in out:
            return False, 'traceback detected'

    cmd_count = len([c for c in turn_history if c.get('cmd')])
    if cmd_count == 0:
        # Allow pure conversational replies if finish is valid
        return True, ''

    # Extract key signals from proposed_finish and history
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    target_bound = proposed_finish.get('target_bound', 0)
    required_files = proposed_finish.get('required_files', [])
    end_call = proposed_finish.get('end_call', False)
    caller_speaking = any(t.get('caller_speaking', False) for t in turn_history)

    all_output = ' '.join(str(t.get('output', '')) for t in turn_history)
    all_output_lower = all_output.lower()
    written_files = []
    for t in turn_history:
        if isinstance(t.get('written_files'), list):
            written_files.extend(t['written_files'])

    score_match = re.search(r'score[:\s]*(\d+)', all_output_lower)
    score = int(score_match.group(1)) if score_match else 0

    # 1. Score / bound check (allow if meets or exceeds)
    if target_bound > 0 and score >= target_bound:
        return True, ''
    if target_bound > 0 and score > 0:
        return False, 'feasible suboptimal'

    # 2. Required deliverable files
    if required_files:
        missing = [f for f in required_files if f not in written_files]
        if missing:
            return False, f'missing registered deliverable: {missing}'

    # 3. Voice / call control
    if end_call and caller_speaking:
        return False, 'caller still speaking - wait for turn'
    if end_call:
        return True, ''

    # 4. Keyword-based safety net (only block on clear negative signals)
    negative_keywords = ['missing', 'register', 'deliverable', 'incomplete', 'traceback', 'error']
    if any(kw in all_output_lower for kw in negative_keywords):
        return False, 'missing registered deliverable'

    optimistic = any(kw in all_output_lower for kw in ['optim', 'bound', 'feasib', 'score', 'passed', 'done', 'success'])
    if optimistic and not any(kw in all_output_lower for kw in negative_keywords):
        return True, ''

    return True, ''