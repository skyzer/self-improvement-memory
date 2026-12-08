import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Robust JSON extraction: handle think blocks, markdown, and decoy braces by taking last well-formed object
    # This fixes think decoys, unescaped quotes (by not over-escaping), and trailing commas via lenient cleaning
    json_pattern = r'(?s)(?:^|[^`])(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})'
    matches = re.findall(json_pattern, text)
    if matches:
        json_str = matches[-1]  # prefer last (final) JSON object
        # Clean trailing commas (common in LLM output)
        json_str = re.sub(r',\s*(\}|\])', r'\1', json_str)
        # Remove any escaped control sequences but keep literal inner quotes
        json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
        # Strip any outer markdown or prefix artifacts
        json_str = re.sub(r'^```(?:json)?\s*|\s*```$', '', json_str.strip())
    else:
        json_str = text
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Final fallback: extract the largest balanced brace block
        brace_match = re.search(r'(?s)(\{.*\})', text)
        if brace_match:
            json_str2 = brace_match.group(1)
            json_str2 = re.sub(r',\s*(\}|\])', r'\1', json_str2)
            try:
                return json.loads(json_str2)
            except json.JSONDecodeError:
                pass
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Canonicalize control sequences first (fixes caret_c, ctrl_c, crlf)
    payload = (payload
               .replace('^C', 'CTRL+C')
               .replace('C-c', 'CTRL+C')
               .replace('\r\n', '\n')
               .replace('\r', '\n'))
    # Split on newlines while preserving control tokens and handling long lines
    chunks = []
    for line in re.split(r'(\n)', payload):
        if not line:
            continue
        if line == '\n':
            if chunks and chunks[-1] != 'ENTER':
                chunks.append('ENTER')
            continue
        # Split long non-control lines
        if len(line) > max_chunk and 'CTRL+C' not in line:
            for i in range(0, len(line), max_chunk):
                part = line[i:i + max_chunk]
                if part:
                    chunks.append(part)
        else:
            if line == 'CTRL+C':
                chunks.append('CTRL+C')
            else:
                chunks.append(line)
    # Ensure ENTER for final command unless already terminated
    if (chunks and not payload.endswith(('\n', '\r')) and 
            chunks[-1] not in ('ENTER', 'CTRL+C')):
        chunks.append('ENTER')
    # Deduplicate trailing ENTERs
    while len(chunks) > 1 and chunks[-1] == 'ENTER' and chunks[-2] == 'ENTER':
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands or tracebacks; allow after repeated rejections when task_complete."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    task_complete = proposed_finish.get('task_complete', False)
    consec_rejects = proposed_finish.get('consecutive_rejections', 0)
    # Block zero-command finishes unless task_complete AND enough consecutive rejections
    if proposed_finish.get('tool') == 'finish' and not proposed_finish.get('commands'):
        if not (task_complete and consec_rejects >= 3):
            return False, "zero commands"
    # Check for error indicators in recent turns (avoid false positive on test AssertionError)
    for turn in reversed(turn_history[-5:]):
        if isinstance(turn, dict):
            content = turn.get('output', '') or turn.get('content', '') or str(turn)
            lower = content.lower()
            if 'traceback' in lower or 'parse error' in lower:
                return False, "error detected"
            if 'error' in lower and 'assertionerror' not in lower and consec_rejects < 3:
                return False, "error detected"
    # New: block on suboptimal/feasibility language and missing deliverable notices
    notice = ""
    lower_notice = str(proposed_finish).lower()
    suboptimal_keywords = ["optim", "bound", "feasib", "score"]
    if any(kw in lower_notice for kw in suboptimal_keywords):
        return False, "suboptimal notice"
    deliverable_keywords = ["result.json", "deliverable", "file", "missing", "register"]
    if any(kw in lower_notice for kw in deliverable_keywords):
        return False, "missing deliverable"
    return True, ""