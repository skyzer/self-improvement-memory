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
    # Better handle unescaped inner quotes by first normalizing literal backslashes before quotes
    json_str = re.sub(r'(?<!\\)\\(["])', r'\\\\\1', json_str)
    # Normalize any remaining escaped control chars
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
        # Special control sequences (do not consume following newline)
        if payload[i:i+3] == 'C-c' or payload[i:i+2] == '^C':
            chunks.append('CTRL+C')
            i += 3 if payload[i:i+3] == 'C-c' else 2
            continue
        if payload[i:i+2] == '\r\n':
            chunks.append('ENTER')
            i += 2
            continue
        if payload[i] in ('\r', '\n'):
            chunks.append('ENTER')
            i += 1
            continue
        # Normal text chunking (split at max_chunk but respect controls)
        end = min(i + max_chunk, n)
        # Avoid cutting inside control or CRLF
        while end < n and (payload[end-1:end+1] in ('^C', 'C-') or payload[end-2:end] == '\r\n'):
            end -= 1
        chunk = payload[i:end]
        if chunk:
            chunks.append(chunk)
        i = end
    # Final ENTER if payload ended with newline (but avoid duplicates)
    if payload.endswith(('\n', '\r', '\r\n')) and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices (unless score meets bound), or missing deliverables."""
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
    # Block on mentions of optimization / feasibility / bound when suboptimal UNLESS score meets bound
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'suboptimal']
    score_match = re.search(r'score[:\s]*(\d+)', content)
    score = int(score_match.group(1)) if score_match else 0
    target_bound = proposed_finish.get('target_bound', 0) if isinstance(proposed_finish, dict) else 0
    if any(kw in lower_content for kw in suboptimal_keywords) and score < target_bound:
        return False, "Suboptimal solution notice"
    # Block if deliverable keywords suggest missing file (e.g. result.json); allow if registered present
    deliverable_keywords = ['result.json', 'deliverable', 'file', 'missing']
    has_deliverable_kw = any(kw in lower_content for kw in deliverable_keywords)
    registered = 'registered' in lower_content or 'register' in lower_content and 'deliverable' in lower_content
    if has_deliverable_kw and not registered:
        return False, "Missing registered deliverable"
    # Voice/caller block while speaking (turn/hang/silence rules)
    voice_keywords = ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang']
    if any(k in lower_content for k in voice_keywords) and ('caller' in lower_content or 'speak' in lower_content):
        return False, "Voice block while caller speaking"
    # Also inspect proposed_finish for explicit rejection signals or allow flag
    if proposed_finish and isinstance(proposed_finish, dict):
        if proposed_finish.get('allow') is False or any(k in str(proposed_finish).lower() for k in ['reject', 'block']):
            return False, "Proposed finish rejected"
        if proposed_finish.get('allow') is True:
            return True, ""
    return True, ""