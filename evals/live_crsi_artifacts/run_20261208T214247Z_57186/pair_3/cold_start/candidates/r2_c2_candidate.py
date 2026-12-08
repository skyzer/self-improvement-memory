import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output. Robust to think blocks, trailing commas, inner quotes."""
    text = raw_text.strip()
    # Extract first JSON-like object, tolerating leading text (e.g. <think>...</think>) and trailing commas
    json_match = re.search(r'(?s)(?<=\n|^)\s*(\{.*\})', text)
    if not json_match:
        json_match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not json_match:
        candidate = text
    else:
        candidate = json_match.group(1)
    # Remove trailing commas before } or ]
    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
    # Better handling of unescaped inner quotes: only escape if they appear inside a "cmd" or similar value
    # Use a more precise substitution that avoids double-escaping valid JSON
    def fix_quotes(m):
        key = m.group(1)
        val = m.group(2)
        if key.strip() in ('"cmd"', '"command"', 'cmd', 'command'):
            fixed_val = val.replace('"', '\\"')
            return f': "{fixed_val}"'
        return m.group(0)
    candidate = re.sub(r'("?(?:cmd|command)"?)\s*:\s*"([^"]*?)(?<!\\)"', fix_quotes, candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Last resort: try to find JSON with more permissive pattern
        json_match2 = re.search(r'(\{.*\})', text, re.DOTALL)
        if json_match2:
            candidate2 = json_match2.group(1)
            candidate2 = re.sub(r',\s*([}\]])', r'\1', candidate2)
            try:
                return json.loads(candidate2)
            except json.JSONDecodeError:
                pass
        return json.loads(text)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport. Splits control sequences, respects max_chunk."""
    if not payload:
        return []
    # Normalize control sequences (handle ^C, C-c, CTRL+C, CR/LF)
    normalized = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    # Split on control markers while preserving them; also treat bare ENTER as control
    # Use re.split with capturing groups for CTRL+C and newlines (ENTER)
    parts = re.split(r'(CTRL\+C|\n)', normalized)
    chunks = []
    current = []
    current_len = 0
    for part in parts:
        if not part:
            continue
        if part == 'CTRL+C':
            if current:
                chunks.append(''.join(current))
                current = []
                current_len = 0
            chunks.append('CTRL+C')
            continue
        if part == '\n':
            if current:
                chunks.append(''.join(current))
                current = []
                current_len = 0
            chunks.append('ENTER')
            continue
        # Regular text; split on whitespace but keep separators
        words = re.split(r'(\s+)', part)
        for word in words:
            if not word:
                continue
            if current_len + len(word) > max_chunk and current:
                chunks.append(''.join(current))
                current = []
                current_len = 0
            current.append(word)
            current_len += len(word)
    if current:
        chunks.append(''.join(current))
    # Fallback for very long payloads without controls
    if len(normalized) > max_chunk * 2 and not any(c in normalized for c in ('CTRL+C', 'ENTER')):
        return [normalized[i:i+max_chunk] for i in range(0, len(normalized), max_chunk)]
    # Ensure we never return empty strings
    return [c for c in chunks if c]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion. Rejects on tracebacks, suboptimal keywords, missing deliverables."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    # Check for error tracebacks or obvious errors in history
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn['output'] or '')
            if any(err in out for err in ('Traceback', 'KeyError', 'Error', 'Exception', 'failed')):
                return False, "error_in_history"
    # Suboptimal / feasible bound notices - check BOTH notice and recent outputs
    notice = str(proposed_finish.get('notice', '') or '')
    lower_notice = notice.lower()
    lower_history = ' '.join(str(t.get('output', '') or '').lower() for t in turn_history[-3:])
    suboptimal_kw = ('optim', 'bound', 'feasib', 'score', 'suboptimal', 'partial')
    if any(kw in lower_notice for kw in suboptimal_kw) or any(kw in lower_history for kw in suboptimal_kw):
        return False, "suboptimal_notice"
    # Must have registered deliverable (e.g. result.json) or explicit task_complete with evidence
    task_complete = proposed_finish.get('task_complete', False)
    has_deliverable = bool(proposed_finish.get('deliverable')) or any(k in lower_notice for k in ('result.json', 'deliverable', 'output file'))
    if not task_complete and not has_deliverable:
        return False, "missing_deliverable"
    # Voice / caller speaking block
    voice_terms = ('caller', 'speaking', 'voice', 'silence', 'turn', 'hang')
    if any(any(term in str(t.get('output', '') or '').lower() for term in voice_terms) for t in turn_history):
        return False, "voice_block"
    return True, ""