import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract outermost JSON object with balanced braces, handling think blocks, decoys, fences
    brace_count = 0
    start = -1
    json_str = text
    for i, c in enumerate(text):
        if c == '{':
            if start == -1:
                start = i
            brace_count += 1
        elif c == '}':
            brace_count -= 1
            if brace_count == 0 and start != -1:
                json_str = text[start:i+1]
                break
    if start == -1:
        json_str = text
    # Tolerate trailing commas
    json_str = re.sub(r',\s*(?=\s*[}\]])', '', json_str)
    # Normalize unescaped inner quotes only inside values (preserve cmd strings like grep "error")
    json_str = re.sub(r'(?<=:\s*"[^"]*?)(?<!\\)"(?=[^"]*?"\s*[},])', '\\"', json_str)
    # Remove prefixes/think blocks
    json_str = re.sub(r'^.*?(\{)', r'\1', json_str, flags=re.DOTALL)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: escape remaining unescaped quotes
        json_str = re.sub(r'(?<!\\)"', '\\"', json_str)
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
        # Split long lines; only add ENTER between chunks, not after last
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
            if i + max_chunk < len(line):
                chunks.append('ENTER')
    # Final ENTER only if original ended with newline (or control) and not already ended with ENTER
    if payload.endswith(('\n', '\r')) and chunks and chunks[-1] != 'ENTER' and chunks[-1] != 'CTRL+C':
        chunks.append('ENTER')
    if 'CTRL+C' in payload and chunks and chunks[-1] != 'ENTER':
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal outputs (unless score meets bound), voice blocks while caller speaking, or missing deliverables."""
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
    # Check for score in output
    score_match = re.search(r'score[:\s]*(\d+)', lower_content)
    score = int(score_match.group(1)) if score_match else 0
    target_bound = 0
    if isinstance(proposed_finish, dict):
        target_bound = proposed_finish.get('target_bound', 80)
    task_complete = proposed_finish.get('task_complete', False) if isinstance(proposed_finish, dict) else False
    # Allow if task_complete and score meets bound
    if task_complete and score >= target_bound:
        return True, ""
    # Block on suboptimal/voice/missing unless above
    notice_keywords = ["optim", "bound", "feasib", "voice", "caller", "speaking", "silence", "turn", "hang"]
    if any(kw in lower_content for kw in notice_keywords):
        if "score" in lower_content and score >= target_bound:
            return True, ""
        return False, "Suboptimal, voice, or missing deliverable detected"
    # Specific missing deliverable block (if keywords present but no registered file output)
    deliverable_keywords = ["result.json", "deliverable", "file", "missing"]
    if any(kw in lower_content for kw in deliverable_keywords) and not any(f in lower_content for f in ["registered", "produced", "written"]):
        return False, "Missing registered deliverable"
    # Inspect proposed_finish for blocks
    if proposed_finish and isinstance(proposed_finish, dict):
        finish_str = str(proposed_finish).lower()
        if any(kw in finish_str for kw in ["voice", "caller", "speak", "silence", "turn", "hang"]) and not task_complete:
            return False, "Voice block while caller speaking"
        if any(kw in finish_str for kw in ["optim", "bound", "feasib", "score"]) and score < target_bound:
            return False, "Suboptimal or missing deliverable in proposal"
    return True, ""