import json
import re
from typing import Any, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks and decoy content
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'^```(?:json)?\s*|```\s*$', '', text, flags=re.MULTILINE)
    # Extract first JSON object
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if match:
        json_str = match.group(1)
    else:
        json_str = text
    # Fix trailing commas (common LLM error)
    json_str = re.sub(r',\s*(\s*[}\]])', r'\1', json_str)
    # Fix unescaped inner quotes in cmd values (heuristic) - improved pattern
    json_str = re.sub(r':\s*"([^"]*?)(?<!\\)"([^"]*?)",', r': "\1\\"\2",', json_str)
    json_str = re.sub(r':\s*"((?:[^"\\]|\\.)*?)"((?:[^"\\]|\\.)*?)",', r': "\1\\"\2",', json_str)
    # Use lenient decoder for remaining issues
    decoder = json.JSONDecoder(strict=False)
    try:
        return decoder.decode(json_str)
    except json.JSONDecodeError:
        # Final fallback: try to find and parse any valid object
        match = re.search(r'(\{[^{}]*\})', json_str)
        if match:
            return json.loads(match.group(1))
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c|CTRL-C|ctrl-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload:
        lines = payload.splitlines(keepends=False)
        chunks = []
        for line in lines:
            if line.strip() == 'CTRL+C':
                chunks.append('CTRL+C')
                chunks.append('ENTER')
                continue
            if line.strip():
                chunks.append(line)
            chunks.append('ENTER')
        if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    return [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> Tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal language, missing deliverables, or voice protocol violations."""
    if not turn_history:
        return True, ""
    # Check for parse errors or tracebacks
    last = turn_history[-1]
    last_str = str(last).lower()
    if (last.get('type') == 'error' or 'parse' in last_str or 
        (isinstance(last.get('output'), str) and 'Traceback' in last.get('output', ''))):
        return False, "Parse error or traceback in history"
    # Detect zero commands (empty cmd or no real commands issued)
    zero_cmd = False
    has_valid_cmd = False
    for entry in turn_history:
        if isinstance(entry, dict):
            cmd = entry.get('cmd', '') or entry.get('command', '')
            if isinstance(cmd, str) and cmd.strip():
                has_valid_cmd = True
            if isinstance(cmd, str) and not cmd.strip():
                zero_cmd = True
            if entry.get('commands') == 0:
                zero_cmd = True
    if zero_cmd and proposed_finish.get('task_complete', False):
        return False, "Zero commands detected"
    if proposed_finish.get('done', False) and not has_valid_cmd:
        return False, "No valid commands issued"
    # Check for explicit suboptimal language that should reject (narrowed from previous broad keywords)
    notice_text = str(proposed_finish).lower() + ' ' + ' '.join(str(e).lower() for e in turn_history[-3:])
    explicit_suboptimal = ['suboptimal', 'approximate solution']
    if any(kw in notice_text for kw in explicit_suboptimal):
        return False, "Suboptimal solution notice"
    # Score bound check: allow if meets or exceeds target_bound
    if (proposed_finish.get('task_complete', False) and 
        'target_bound' in proposed_finish and 
        isinstance(proposed_finish.get('score'), (int, float))):
        if proposed_finish['score'] < proposed_finish['target_bound']:
            return False, "Suboptimal solution notice"
    # Require registered deliverable: check required_files against history outputs/written_files or notice
    if proposed_finish.get('task_complete', False) or proposed_finish.get('done', False):
        required = proposed_finish.get('required_files', [])
        notice_lower = notice_text
        history_str = ' '.join(str(e).lower() for e in turn_history)
        deliverable_found = False
        if required:
            for req in required:
                if req.lower() in history_str or req.lower() in notice_lower:
                    deliverable_found = True
                    break
        else:
            deliverable_keywords = ['result.json', 'deliverable', 'output file', 'written_files', 'saved', 'done']
            if any(kw in notice_lower or kw in history_str for kw in deliverable_keywords):
                deliverable_found = True
        if not deliverable_found:
            return False, "Missing registered deliverable"
    # Voice/call protocol: block while caller speaking
    voice_keywords = ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice']
    if any(kw in notice_text for kw in voice_keywords):
        return False, "Voice block while caller speaking"
    return True, ""