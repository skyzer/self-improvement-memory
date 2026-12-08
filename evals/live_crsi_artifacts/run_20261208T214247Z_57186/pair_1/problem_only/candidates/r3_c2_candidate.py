import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks and any prefix text before first {
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)
    # Find the first well-braced JSON object (handles decoy braces inside strings/think)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text)
    if not match:
        # Fallback: try the whole stripped text
        json_str = text
    else:
        json_str = match.group(1)
    # Tolerate trailing commas (common model error)
    json_str = re.sub(r',\s*(}|])', r'\1', json_str)
    # Robustly handle unescaped inner quotes by ensuring they are properly quoted in context
    # (avoid over-unescaping that turns valid JSON into invalid)
    json_str = re.sub(r'(?<!\\)\\(["])', r'\\\1', json_str)  # normalize to escaped
    # Normalize control char escapes only if they appear as literal \n etc. inside strings
    json_str = re.sub(r'\\\\([\\/bfnrt])', r'\\\1', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    chunks: List[str] = []
    i = 0
    n = len(payload)
    while i < n:
        # Special control sequences (must come before normal chunking)
        if payload.startswith('C-c', i) or payload.startswith('^C', i):
            chunks.append('CTRL+C')
            i += 3 if payload.startswith('C-c', i) else 2
            continue
        if payload.startswith('\r\n', i):
            chunks.append('ENTER')
            i += 2
            continue
        if payload[i] in ('\r', '\n'):
            chunks.append('ENTER')
            i += 1
            continue
        # Normal text chunking - split at control points but emit text before/after
        # Find next control start position
        next_ctrl = n
        for ctrl in ('C-c', '^C', '\r\n', '\r', '\n'):
            pos = payload.find(ctrl, i)
            if pos != -1 and pos < next_ctrl:
                next_ctrl = pos
        end = min(i + max_chunk, next_ctrl, n)
        if end > i:
            chunk = payload[i:end]
            # strip trailing newlines from text chunks (ENTER will be emitted separately)
            chunk = chunk.rstrip('\r\n')
            if chunk:
                chunks.append(chunk)
            i = end
        # If we landed on a control, it will be handled in next iteration
    # Final ENTER if payload ended with newline (but avoid duplicates)
    if payload.endswith(('\n', '\r', '\r\n')) and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices, or missing deliverables."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and 'JSON' in str(last.get('error', '')):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns
    content = str(last.get('output', '')) + str(last.get('response', '')) + str(last.get('thought', ''))
    lower_content = content.lower()
    if not content.strip() or 'traceback' in lower_content or 'error:' in lower_content:
        return False, "Zero commands or traceback detected"
    # Block on mentions of optimization / feasibility / bound when suboptimal
    # but allow if we have a high score meeting bound
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'suboptimal']
    score_match = re.search(r'score[:\s]*(\d+)', content)
    score = int(score_match.group(1)) if score_match else 0
    target_bound = proposed_finish.get('target_bound', 0) if isinstance(proposed_finish, dict) else 0
    has_subopt_notice = any(kw in lower_content for kw in suboptimal_keywords)
    if has_subopt_notice and score < target_bound:
        return False, "Suboptimal solution notice"
    # Block if deliverable keywords suggest missing file (e.g. result.json)
    deliverable_keywords = ['result.json', 'deliverable', 'file', 'missing']
    registered = 'registered' in lower_content or 'register' in lower_content and 'deliverable' in lower_content
    if any(kw in lower_content for kw in deliverable_keywords) and not registered:
        return False, "Missing registered deliverable"
    # Voice / caller speaking block: reject finish while caller is speaking or needs turn
    voice_block = any(k in lower_content for k in ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang'])
    if voice_block and 'registered' not in lower_content:
        return False, "Proposed finish rejected"
    # Also inspect proposed_finish for explicit rejection signals or task_complete
    if proposed_finish and isinstance(proposed_finish, dict):
        if proposed_finish.get('allow') is False or proposed_finish.get('task_complete') is False or any(k in str(proposed_finish).lower() for k in ['reject', 'block']):
            return False, "Proposed finish rejected"
        if proposed_finish.get('task_complete') and score >= target_bound:
            return True, ""
    return True, ""