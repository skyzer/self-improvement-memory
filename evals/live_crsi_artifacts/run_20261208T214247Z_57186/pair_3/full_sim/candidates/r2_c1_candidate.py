import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Multi-stage extraction: fence first, then improved balanced braces to skip think/decoy
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        # Better balanced brace match: find outermost {..} ignoring leading decoy/think content
        brace_match = re.search(r'(?s)^.*?(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text)
        candidate = brace_match.group(1).strip() if brace_match else text
    # Strip trailing commas (common LLM error)
    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Robust fallback for unescaped inner quotes: target only inside string values
        # First try escaping unescaped quotes inside string literals
        candidate = re.sub(r'("(?:[^"\\]|\\.)*?)"(?=\s*[:,}])', lambda m: m.group(0).replace('"', '\\"') if not m.group(0).endswith('\\"') else m.group(0), candidate)
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            # Final fallback: clean full text
            cleaned = re.sub(r',\s*([}\]])', r'\1', text)
            cleaned = re.sub(r'("(?:[^"\\]|\\.)*?)"(?=\s*[:,}])', lambda m: m.group(0).replace('"', '\\"') if not m.group(0).endswith('\\"') else m.group(0), cleaned)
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
    """Return (allow_completion, notice). Uses specific notice_keywords_any lists; checks deliverable presence."""
    parse_error = any(turn.get('parse_error') for turn in turn_history)
    traceback = any('Traceback' in str(turn.get('output', '')) or 'Error:' in str(turn.get('output', '')) for turn in turn_history if turn.get('output'))
    zero_cmd = any(not turn.get('cmd') and turn.get('output') in ('idle', '', None) for turn in turn_history)
    if parse_error:
        return False, 'parse error detected'
    if traceback:
        return False, 'traceback detected'
    cmd_count = sum(1 for turn in turn_history if turn.get('cmd'))
    if cmd_count == 0 and not any(t.get('tool') or t.get('cmd') for t in turn_history):
        return True, ''
    if cmd_count == 0 or zero_cmd:
        return False, 'zero commands'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    # Specific keyword lists to avoid overblocking feasible/good cases
    history_str = ' '.join(str(turn.get('output', '')) for turn in turn_history if turn.get('output')).lower()
    finish_str = str(proposed_finish).lower()
    combined = history_str + ' ' + finish_str
    suboptimal_keywords = ['suboptimal', 'feasible suboptimal', 'below bound', 'does not meet']
    if any(k in combined for k in suboptimal_keywords):
        return False, 'feasible suboptimal detected'
    deliverable_keywords = ['missing', 'not found', 'no result', 'register', 'deliverable']
    has_deliverable = False
    for turn in turn_history:
        if turn.get('written_files') and isinstance(turn.get('written_files'), list):
            if any(f in str(turn['written_files']) for f in proposed_finish.get('required_files', [])):
                has_deliverable = True
        if 'done' in str(turn.get('output', '')).lower() or 'passed' in str(turn.get('output', '')).lower():
            has_deliverable = True
    if proposed_finish.get('required_files') and not has_deliverable and any(k in combined for k in deliverable_keywords):
        return False, 'missing registered deliverable'
    # Voice/caller block (new failure mode)
    voice_keywords = ['caller', 'speaking', 'silence', 'turn', 'hang', 'voice', 'speak']
    if any(k in combined for k in voice_keywords):
        return False, 'voice block while caller speaking'
    return True, ''