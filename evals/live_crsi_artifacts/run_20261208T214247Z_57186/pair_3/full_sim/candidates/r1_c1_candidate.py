import json
import re
from typing import Any, Dict, List, Tuple
import ast

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Multi-stage extraction: fence, balanced braces, or prefix strip
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        # Balanced brace extraction to handle decoy braces
        brace_match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
        candidate = brace_match.group(1).strip() if brace_match else text
    # Tolerant JSON: remove trailing commas, unescape inner quotes
    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)  # trailing comma
    candidate = re.sub(r'(?<!\\)"', r'\\"', candidate)  # unescape inner " to \\"
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        try:
            # Fallback: strip outer, try literal_eval for robustness
            inner = candidate.strip('"\'')
            return ast.literal_eval(inner) if inner.startswith('{') else json.loads(inner)
        except:
            try:
                return json.loads(text)
            except:
                return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control signals
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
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
            c = c.rstrip('\r\n')
            if c == 'CTRL+C':
                result.append('CTRL+C')
                result.append('ENTER')
            elif c:
                result.append(c)
                if '\n' in payload:  # original had newline
                    result.append('ENTER')
        return result
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks; allows conversational; checks suboptimal/missing via keywords."""
    has_cmd = False
    has_error = False
    has_traceback = False
    outputs = []
    for turn in turn_history:
        if turn.get('parse_error'):
            has_error = True
        if turn.get('cmd'):
            has_cmd = True
        out = str(turn.get('output', ''))
        outputs.append(out)
        if 'Traceback' in out or 'Error:' in out:
            has_traceback = True
    if has_error:
        return False, 'parse error detected'
    if has_traceback:
        return False, 'traceback detected'
    if not has_cmd:
        # Allow pure conversational replies (non-empty assistant output)
        if any(turn.get('role') == 'assistant' and turn.get('content') for turn in turn_history if isinstance(turn, dict)):
            return True, ''
        return False, 'zero commands'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    # Suboptimal / missing deliverable checks via keywords
    all_text = ' '.join(outputs + [str(proposed_finish)]).lower()
    block_keywords = ['optim', 'bound', 'feasib', 'score', 'result.json', 'deliverable', 'file', 'missing', 'voice', 'caller', 'speaking']
    for kw in block_keywords:
        if kw in all_text:
            return False, f'notice: {kw}'
    return True, ''