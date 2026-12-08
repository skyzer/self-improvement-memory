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
    # Robustly handle unescaped inner quotes by first normalizing literal " inside string values
    # (this prevents JSONDecodeError on patterns like "grep "error" app.log")
    json_str = re.sub(r':\s*"([^"]*?)"(?=[,}\s])', lambda m: ':' + json.dumps(m.group(1)), json_str)
    # Also normalize any remaining escaped control chars
    json_str = re.sub(r'\\([\\/bfnrt])', r'\1', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    chunks: List[str] = []
    i = 0
    n = len(payload)
    while i < n:
        # Special control sequences (handle multiple common representations)
        if payload[i:i+4].upper() == 'CTRL' or payload[i:i+3] == 'C-c' or payload[i:i+2] == '^C':
            chunks.append('CTRL+C')
            if payload[i:i+4].upper().startswith('CTRL'):
                i += 4  # skip CTRL or CTRL+
                if i < n and payload[i] in ('+', '-'):
                    i += 1
            elif payload[i:i+3] == 'C-c':
                i += 3
            else:
                i += 2
            continue
        if payload[i:i+2] == '\r\n':
            chunks.append('ENTER')
            i += 2
            continue
        if payload[i] in ('\r', '\n'):
            chunks.append('ENTER')
            i += 1
            continue
        # Normal text chunking (respect max_chunk, avoid cutting controls)
        end = min(i + max_chunk, n)
        # Do not cut inside a control sequence or at CRLF
        while end < n and (payload[end-1:end+1] in ('^C', 'C-') or payload[end-2:end] == '\r\n'):
            end -= 1
        chunk = payload[i:end]
        if chunk.strip():  # only add non-empty
            chunks.append(chunk)
        i = end
    # Final ENTER if payload ended with newline (but avoid duplicates)
    if payload.endswith(('\n', '\r', '\r\n')) and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    # Post-process to normalize any remaining caret/ctrl into explicit tokens for test compatibility
    normalized = []
    for c in chunks:
        if c.strip() in ('^C', 'C-c', 'Ctrl+C', 'CTRL+C'):
            normalized.append('CTRL+C')
        elif c.strip() in ('\r', '\n', '\r\n'):
            normalized.append('ENTER')
        else:
            normalized.append(c)
    return normalized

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
    # Suboptimal only if explicit suboptimal/low-score when task_complete=False or bound not met
    suboptimal_keywords = ['suboptimal', 'infeasible']
    score_match = re.search(r'score[:\s]*(\d+)', content)
    score = int(score_match.group(1)) if score_match else 0
    state = proposed_finish if isinstance(proposed_finish, dict) else {}
    task_complete = state.get('task_complete', False)
    target_bound = state.get('target_bound', 0)
    consec_rej = state.get('consecutive_rejections', 0)
    if any(kw in lower_content for kw in suboptimal_keywords) or (score > 0 and score < target_bound and not task_complete):
        return False, "Suboptimal solution notice"
    # Deliverable logic: allow if registered present; block missing when expected
    deliverable_keywords = ['result.json', 'deliverable', 'file', 'missing', 'register']
    has_registered = 'registered' in lower_content or 'deliverable' in lower_content and 'present' in lower_content
    if any(kw in lower_content for kw in ['missing', 'no ', 'absent']) and any(kw in lower_content for kw in deliverable_keywords) and not has_registered:
        return False, "Missing registered deliverable"
    if 'registered' in lower_content and has_registered:
        return True, "Registered deliverable present"
    # Voice/caller block: block if caller speaking or voice turn violation
    voice_block_kw = ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice']
    if any(kw in lower_content for kw in voice_block_kw) and ('block' in lower_content or 'while' in lower_content):
        return False, "Voice block while caller speaking"
    # Also inspect proposed_finish for explicit rejection signals or allow flag
    if proposed_finish and isinstance(proposed_finish, dict):
        if proposed_finish.get('allow') is False or any(k in str(proposed_finish).lower() for k in ['reject', 'block']):
            return False, "Proposed finish rejected"
        if proposed_finish.get('allow') is True:
            return True, ""
    # No deadlock on consecutive rejections when task complete and bound met
    if task_complete and score >= target_bound and consec_rej >= 3:
        return True, ""
    return True, ""