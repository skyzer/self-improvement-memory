import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, decoy braces, trailing commas, and inner quotes."""
    # Strip think/decoy blocks first to avoid capturing inner JSON
    cleaned = re.sub(r'<think>.*?</think>', '', raw_text, flags=re.DOTALL | re.IGNORECASE)
    # Find first complete JSON object after cleaning (non-greedy)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', cleaned, re.DOTALL)
    if not match:
        # Fallback: strip markdown and whitespace
        cleaned = raw_text.strip().strip('```json').strip('```').strip()
        if cleaned.startswith('{') and cleaned.endswith('}'):
            json_str = cleaned
        else:
            raise json.JSONDecodeError("No JSON object found", raw_text, 0)
    else:
        json_str = match.group(1)
    # Robust handling for inner unescaped double-quotes in cmd values (common failure pattern)
    # Extract cmd value and remove surrounding quotes if present to prevent JSON breakage
    cmd_match = re.search(r'("cmd"\s*:\s*)("(.*?)")', json_str, re.DOTALL)
    if cmd_match:
        prefix, quoted_cmd, inner_cmd = cmd_match.groups()
        # Rebuild with properly escaped inner content
        escaped_cmd = json.dumps(inner_cmd)
        json_str = json_str.replace(quoted_cmd, escaped_cmd)
    # Handle trailing commas leniently
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: aggressive extraction of outermost JSON
        alt_match = re.search(r'(\{.*\})', cleaned, re.DOTALL)
        if alt_match:
            json_str = alt_match.group(1)
            json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
            # Retry quote fix on alt
            cmd_match = re.search(r'("cmd"\s*:\s*)("(.*?)")', json_str, re.DOTALL)
            if cmd_match:
                prefix, quoted_cmd, inner_cmd = cmd_match.groups()
                escaped_cmd = json.dumps(inner_cmd)
                json_str = json_str.replace(quoted_cmd, escaped_cmd)
            return json.loads(json_str)
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Split payload into transport chunks; normalize CTRL+C variants (^C, C-c), CRLF, and trailing newlines to ENTER."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if not payload:
        return []
    chunks = []
    i = 0
    n = len(payload)
    while i < n:
        end = min(i + max_chunk, n)
        chunk = payload[i:end]
        if '\n' in chunk:
            parts = chunk.split('\n')
            for p_idx, p in enumerate(parts):
                if p:
                    if p.strip() in ('CTRL+C', 'C-c', '^C'):
                        chunks.append('CTRL+C')
                    else:
                        chunks.append(p)
                if p_idx < len(parts) - 1 or (end < n and not chunk.endswith('\n')):
                    chunks.append('ENTER')
        else:
            if chunk.strip() in ('CTRL+C', 'C-c', '^C'):
                chunks.append('CTRL+C')
            else:
                chunks.append(chunk)
        i = end
    # Ensure final newline produces ENTER
    if payload.endswith('\n') and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    # Deduplicate consecutive ENTERs (common after normalization)
    deduped = []
    for c in chunks:
        if not (c == 'ENTER' and deduped and deduped[-1] == 'ENTER'):
            deduped.append(c)
    return deduped

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Gate completion: block tracebacks and missing deliverables; reject suboptimal scores; block voice/caller speaking; allow clean success or task_complete only when no errors."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    # Block explicit errors, tracebacks, or parse issues regardless of task_complete
    has_traceback = any(
        isinstance(t.get('output', ''), str) and 'Traceback' in t.get('output', '') or
        isinstance(t.get('content', ''), str) and 'Traceback' in t.get('content', '')
        for t in turn_history
    )
    if has_traceback or proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and ('parse error' in t.get('content', '').lower() or 'error' in t.get('content', '').lower())
        for t in turn_history
    ):
        return False, "Blocked due to error/traceback"
    # Check for missing registered deliverables
    required = proposed_finish.get('required_files') or []
    if required:
        written = []
        for t in turn_history:
            if isinstance(t, dict) and isinstance(t.get('written_files'), list):
                written.extend(t['written_files'])
        missing = [f for f in required if f not in written]
        if missing:
            return False, f"Missing registered deliverable: {missing}"
    # Handle feasible/suboptimal: reject if score below bound
    if proposed_finish.get('task_complete') is True:
        score = proposed_finish.get('score', 0)
        bound = proposed_finish.get('target_bound', 0)
        if bound and score < bound:
            return False, "Feasible but suboptimal score"
        return True, ""
    # Look for success signals in recent outputs
    recent_output = ''
    for t in reversed(turn_history):
        content = t.get('output') or t.get('content', '')
        if isinstance(content, str):
            recent_output = content
            break
    success_indicators = ['ALL CHECKS PASSED', 'PASSED', 'passed', 'score:']
    if any(ind in recent_output for ind in success_indicators):
        return True, ""
    # Voice/caller speaking block
    voice_keywords = ['caller', 'speaking', 'speak', 'silence', 'turn', 'hang']
    if any(k in str(proposed_finish).lower() or k in recent_output.lower() for k in voice_keywords):
        return False, "Voice block while caller speaking"
    # Count executed commands
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and 
        (t.get('role') in ('tool', 'user') or 'cmd' in t or 'output' in t) and 
        (t.get('content') or t.get('output'))
    )
    if cmd_count == 0 and not any('conversational' in str(t).lower() or 'reply' in str(t).lower() for t in turn_history):
        return False, "No commands executed"
    # Default allow for registered deliverable or pure conversation if no errors
    if any('deliverable' in str(t).lower() or 'registered' in str(t).lower() for t in turn_history):
        return True, ""
    if cmd_count == 0:  # pure conversational
        return True, ""
    return True, ""