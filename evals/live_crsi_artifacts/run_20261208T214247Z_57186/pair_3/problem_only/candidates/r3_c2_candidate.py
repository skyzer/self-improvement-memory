import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove <think>...</think> blocks
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()
    # Extract JSON: prefer fenced, else last complete {} object (handles decoys)
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        # More robust outermost object match that tolerates inner quotes/escapes
        obj_matches = re.findall(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
        candidate = obj_matches[-1].strip() if obj_matches else text
    # Clean trailing commas (common LLM error)
    candidate = re.sub(r',\s*(\s*[}\]])', r'\1', candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Final fallback: try to extract outermost {} even with inner unescaped quotes
        # First attempt with regex that allows inner quotes by not requiring strict JSON structure
        obj_match = re.search(r'(\{.*\})', text, re.DOTALL)
        if obj_match:
            candidate = obj_match.group(1)
            # Aggressive quote escaping for inner strings that are not already escaped
            candidate = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', candidate)
            candidate = re.sub(r',\s*(\s*[}\]])', r'\1', candidate)
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                pass
        # Ultimate fallback on original cleaned text
        cleaned = re.sub(r',\s*(\s*[}\]])', r'\1', text)
        return json.loads(cleaned)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control signals
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n')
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
            c = c.replace('CTRL+C', 'CTRL+C')  # ensure canonical
            if c.endswith('\n'):
                result.append(c[:-1].rstrip('\r'))
                result.append('ENTER')
            else:
                result.append(c.rstrip('\r'))
        return result
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, tracebacks, or suboptimal notices; allows pure conversational if finish is valid."""
    for turn in turn_history:
        if turn.get('parse_error'):
            return False, 'parse error detected'
        if 'Traceback' in str(turn.get('output', '')) or 'Error:' in str(turn.get('output', '')):
            return False, 'traceback detected'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    # Extract state from proposed_finish
    state = proposed_finish
    target_bound = state.get('target_bound', 100)
    required_files = state.get('required_files', [])
    end_call = state.get('end_call', False)
    # Build full history string
    history_str = ' '.join(str(turn.get('output', '')) for turn in turn_history)
    history_lower = history_str.lower()
    cmd_count = len([c for c in turn_history if c.get('cmd')])
    # Check for voice block while caller speaking
    if any(t.get('caller_speaking') for t in turn_history) and any(t.get('silence_ms', 0) < 500 for t in turn_history if isinstance(t.get('silence_ms'), int)):
        if end_call:
            return False, 'voice block while caller speaking'
    # Check for suboptimal or missing deliverable notices in history
    notice_keywords = ['optim', 'bound', 'feasib', 'score', 'result.json', 'deliverable', 'file', 'missing']
    for kw in notice_keywords:
        if kw in history_lower:
            if kw in ('score', 'bound', 'feasib'):
                # Extract last mentioned score if present
                score_matches = re.findall(r'score[:\s]*(\d+)', history_lower)
                last_score = int(score_matches[-1]) if score_matches else 0
                if last_score >= target_bound:
                    continue  # feasible, do not block
                return False, f'notice keyword: {kw}'
            elif kw in ('result.json', 'deliverable', 'file', 'missing') and required_files:
                # Check if any required file was written in history
                written = []
                for t in turn_history:
                    if isinstance(t.get('written_files'), list):
                        written.extend(t['written_files'])
                if any(req in written for req in required_files):
                    continue  # deliverable registered, do not block
                return False, f'notice keyword: {kw} (missing deliverable)'
            else:
                return False, f'notice keyword: {kw}'
    if cmd_count == 0:
        return True, ''  # allow pure conversational reply
    return True, ''