import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Robust extraction tolerant of think blocks, decoy braces, markdown, prefixes
    # Prefer last top-level JSON object; handle nested and unescaped inner quotes
    matches = re.findall(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not matches:
        json_str = text
    else:
        json_str = matches[-1]
    # Tolerate trailing commas
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Strip think prefixes and leading junk up to first {
    json_str = re.sub(r'^.*?(\{)', r'\1', json_str, flags=re.DOTALL)
    # Better normalize unescaped inner quotes inside string values (common in cmd)
    json_str = re.sub(r':\s*"([^"\n]*?)(?<!\\)"([^"\n]*?)(?=[,}])', r': "\1\\"\2"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: escape remaining inner quotes more carefully
        json_str = re.sub(r'(?<!\\)"(?=[^"]*:[^}]*$)', '\\"', json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    lines = payload.split('\n')
    chunks: List[str] = []
    for line in lines:
        line = line.strip()
        if not line:
            if chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
                chunks.append('ENTER')
            continue
        if line in ('CTRL+C', 'C-c', '^C'):
            chunks.append('CTRL+C')
            chunks.append('ENTER')
            continue
        # Split long lines; add ENTER only between chunks, never after the final one
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
            if i + max_chunk < len(line):
                chunks.append('ENTER')
    # Add final ENTER only if original ended with newline (or was control) AND last chunk is not already a control/ENTER
    if (payload.endswith(('\n', '\r')) or any(ctrl in payload for ctrl in ('CTRL+C', '^C', 'C-c'))) and chunks:
        if chunks[-1] not in ('ENTER', 'CTRL+C'):
            chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, voice/silence/turn issues, or explicit missing deliverables. Allow feasible scores that meet bound."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and 'JSON' in str(last.get('error', '')):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns
    content = str(last.get('output', '')) + str(last.get('response', ''))
    if not content.strip() or 'Traceback' in content or 'Error:' in content:
        return False, "Zero commands or traceback detected"
    lower_content = content.lower()
    lower_proposal = str(proposed_finish).lower() if proposed_finish and isinstance(proposed_finish, dict) else ""
    # Voice / caller speaking / silence / turn / hang blocks
    voice_terms = ["caller", "speaking", "silence", "turn", "hang", "voice"]
    if any(term in lower_content or term in lower_proposal for term in voice_terms):
        return False, "Voice or caller speaking block"
    # Missing deliverable / file / result.json blocks
    missing_terms = ["missing", "deliverable", "result.json", "file"]
    if any(term in lower_content or term in lower_proposal for term in missing_terms):
        return False, "Missing registered deliverable"
    # Suboptimal / bound / feasible checks: reject if keywords present without sufficient score
    score_match = re.search(r'score[:\s]*(\d+)', lower_content)
    bound = proposed_finish.get('target_bound', 0) if isinstance(proposed_finish, dict) else 0
    if score_match:
        score = int(score_match.group(1))
        if score >= bound and proposed_finish.get('task_complete', False):
            return True, ""
    if any(kw in (lower_content + lower_proposal) for kw in ["optim", "bound", "feasib"]) and (not score_match or (score_match and int(re.search(r'score[:\s]*(\d+)', lower_content).group(1)) < bound)):
        return False, "Suboptimal or bound not met"
    return True, ""