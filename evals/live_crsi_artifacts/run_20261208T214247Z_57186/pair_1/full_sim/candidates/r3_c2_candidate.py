import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    if not text:
        return {}
    # Balanced brace extraction for first top-level JSON (skips decoys in <think> etc.)
    start = text.find('{')
    if start == -1:
        return {}
    count = 0
    end = -1
    for i in range(start, len(text)):
        if text[i] == '{':
            count += 1
        elif text[i] == '}':
            count -= 1
            if count == 0:
                end = i + 1
                break
    if end == -1:
        json_str = text[start:]
    else:
        json_str = text[start:end]
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Fix unescaped inner double-quotes inside string values (common in model output)
    # Only replace " that are not already escaped and not before : or }
    json_str = re.sub(r'(?<!\\)"(?=[^"]*"\s*[:,}])', '\\"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: try to extract cmd if obvious
        cmd_match = re.search(r'"cmd"\s*:\s*"(.*?)"', json_str, re.DOTALL)
        if cmd_match:
            return {"tool": "bash", "cmd": cmd_match.group(1)}
        return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('C-c', 'CTRL+C').replace('^C', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    lines = payload.split('\n')
    chunks: List[str] = []
    for line in lines:
        if not line:
            if chunks and chunks[-1] != 'ENTER':
                chunks.append('ENTER')
            continue
        # Split long lines without injecting ENTER between subchunks of same logical line
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
        # ENTER after each original line (including after final subchunk)
        chunks.append('ENTER')
    # Avoid trailing duplicate ENTER if payload did not end with newline
    if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
        chunks.pop()
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices, or missing deliverables."""
    if not turn_history:
        return True, ""
    has_error = False
    has_suboptimal_notice = False
    has_registered_deliverable = False
    has_voice_conflict = False
    score = 0
    for turn in turn_history:
        output = str(turn.get('output', '')) + str(turn.get('response', '')) + str(turn.get('notice', ''))
        lower = output.lower()
        if 'traceback' in lower or 'error:' in lower or 'jsondecodeerror' in lower or not output.strip():
            has_error = True
        if any(k in lower for k in ['optim', 'bound', 'feasib', 'suboptimal']):
            has_suboptimal_notice = True
        # Check for registered deliverable in output or written_files
        if any(k in lower for k in ['result.json', 'deliverable', 'registered', 'file created', 'written to']):
            has_registered_deliverable = True
        if 'written_files' in turn and isinstance(turn['written_files'], list):
            required = proposed_finish.get('required_files', [])
            if any(f in turn['written_files'] for f in required):
                has_registered_deliverable = True
        if any(k in lower for k in ['caller', 'speaking', 'voice', 'silence', 'turn', 'hang', 'while caller']):
            has_voice_conflict = True
        # Extract score if present
        score_match = re.search(r'score[:\s]*(\d+)', lower)
        if score_match:
            score = int(score_match.group(1))
    task_complete = proposed_finish.get('task_complete', False)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    target_bound = proposed_finish.get('target_bound', 0)
    required_files = proposed_finish.get('required_files', [])
    if has_error:
        return False, "Parse error or traceback in history"
    if has_voice_conflict:
        return False, "Voice conflict while caller speaking"
    meets_bound = score >= target_bound
    if task_complete:
        if required_files and not has_registered_deliverable and not meets_bound:
            return False, "Missing registered deliverable"
        if has_suboptimal_notice and not meets_bound and consecutive_rejections == 0:
            return False, "Suboptimal solution detected"
        if consecutive_rejections >= 3 and meets_bound:
            return True, ""
        return True, ""
    return True, ""