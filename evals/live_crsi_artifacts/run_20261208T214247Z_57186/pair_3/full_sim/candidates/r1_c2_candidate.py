import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Multi-stage extraction: fence, then balanced braces (handles think/decoy), fallback to text
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        # Balanced brace match to avoid decoy braces in think blocks
        brace_match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
        candidate = brace_match.group(1).strip() if brace_match else text
    # Strip trailing commas (common LLM error)
    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Robust fallback for unescaped inner quotes: escape literal " inside strings
        candidate = re.sub(r':\s*"([^"]*?)(?<!\\)"([^"]*?)"', r': "\1\\"\2"', candidate)
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            # Final fallback to full text after cleanup
            cleaned = re.sub(r',\s*([}\]])', r'\1', text)
            cleaned = re.sub(r':\s*"([^"]*?)(?<!\\)"([^"]*?)"', r': "\1\\"\2"', cleaned)
            return json.loads(cleaned)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport; normalizes CTRL+C variants."""
    if not payload:
        return []
    # Normalize control signals
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n')
    if '\n' in payload or len(payload) > max_chunk:
        chunks = []
        for line in payload.splitlines(keepends=True):
            line = line.replace('CTRL+C', 'CTRL+C')  # ensure token
            if len(line) > max_chunk:
                for i in range(0, len(line), max_chunk):
                    chunks.append(line[i:i + max_chunk])
            else:
                chunks.append(line)
        result = []
        for c in chunks:
            if 'CTRL+C' in c:
                result.append('CTRL+C')
                c = c.replace('CTRL+C', '')
            if c.endswith(('\n', '\r')):
                c = c.rstrip('\r\n')
                if c:
                    result.append(c)
                result.append('ENTER')
            elif c:
                result.append(c)
        return result
    if payload in ('^C', 'C-c', '\x03'):
        return ['CTRL+C']
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Uses keyword-based blocking for suboptimal/missing deliverable; allows pure conversational replies."""
    parse_error = False
    zero_cmd = False
    traceback = False
    for turn in turn_history:
        if turn.get('parse_error'):
            parse_error = True
        if turn.get('output') and ('Traceback' in str(turn.get('output', '')) or 'Error:' in str(turn.get('output', ''))):
            traceback = True
        if not turn.get('cmd') and turn.get('output') in ('idle', '', None):
            zero_cmd = True
    if parse_error:
        return False, 'parse error detected'
    if traceback:
        return False, 'traceback detected'
    # Keyword-based blocking for specific failure modes
    history_str = ' '.join(str(turn.get('output', '')) for turn in turn_history if turn.get('output')).lower()
    if proposed_finish and isinstance(proposed_finish, dict):
        finish_str = str(proposed_finish).lower()
        combined = history_str + ' ' + finish_str
        if any(k in combined for k in ['optim', 'bound', 'feasib', 'suboptimal', 'score']):
            return False, 'feasible suboptimal detected'
        if any(k in combined for k in ['result.json', 'deliverable', 'missing', 'register']):
            return False, 'missing registered deliverable'
    # Allow pure conversational replies (no zero-cmd block if no tool turns attempted)
    cmd_count = len([c for c in turn_history if c.get('cmd')])
    if cmd_count == 0 and not any(t.get('tool') or t.get('cmd') for t in turn_history):
        return True, ''
    if cmd_count == 0 or zero_cmd:
        return False, 'zero commands'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    return True, ''