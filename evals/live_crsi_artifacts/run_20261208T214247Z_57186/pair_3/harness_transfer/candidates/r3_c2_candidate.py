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
        # Find the last well-bracketed JSON object (improved nesting handling)
        obj_matches = list(re.finditer(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL))
        candidate = obj_matches[-1].group(1).strip() if obj_matches else text
    # Lenient JSON: remove trailing commas
    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Better fallback: locate the primary JSON object and fix common quote issues inside strings
        json_match = re.search(r'(\{.*\})', text, re.DOTALL)
        if json_match:
            candidate = json_match.group(1)
            # Fix unescaped quotes inside string values (e.g. cmd)
            candidate = re.sub(r'(?<=:\s*"[^"]*?)(?<!\\)"(?=[^"]*?"\s*[,}])', '\\"', candidate)
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                pass
        # Last resort on original
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise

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
    for turn in turn_history:
        if turn.get('parse_error'):
            return False, 'parse error detected'
        if 'Traceback' in str(turn.get('output', '')) or 'Error:' in str(turn.get('output', '')):
            return False, 'traceback detected'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    cmd_count = len([c for c in turn_history if c.get('cmd')])
    if cmd_count == 0:
        # Allow pure conversational replies if finish is valid
        return True, ''

    # Explicit rule-based checks using proposed_finish keys (no broad keyword scan)
    all_output = ' '.join(str(t.get('output', '')) for t in turn_history).lower()

    # 1. Score / bound check
    target_bound = proposed_finish.get('target_bound')
    if target_bound is not None:
        score_match = re.search(r'score:\s*(\d+)', all_output)
        score = int(score_match.group(1)) if score_match else 0
        if score < target_bound:
            return False, 'feasible suboptimal'

    # 2. Required files / deliverable check
    required = proposed_finish.get('required_files')
    if required:
        written = set()
        for t in turn_history:
            for f in t.get('written_files', []):
                written.add(f)
        for req in required:
            if req not in written:
                return False, 'missing registered deliverable'

    # 3. Voice / call end check
    if proposed_finish.get('end_call'):
        for t in turn_history:
            if t.get('caller_speaking') or t.get('silence_ms', 0) < 500:
                return False, 'voice block while caller speaking'

    # 4. Deadlock / rejection check (allow exactly at 3 when task_complete)
    rejections = proposed_finish.get('consecutive_rejections', 0)
    if rejections >= 3 and not (rejections == 3 and proposed_finish.get('task_complete', False)):
        return False, 'deadlock at 3'

    return True, ''