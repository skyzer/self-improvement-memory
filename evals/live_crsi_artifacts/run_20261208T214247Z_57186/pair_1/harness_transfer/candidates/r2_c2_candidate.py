import json
import re
from typing import Any, Dict, List, Tuple
from json.decoder import JSONDecodeError

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    if not text:
        return {}
    # Find the LAST JSON object to skip decoy braces inside <think> blocks
    matches = list(re.finditer(r'(\{.*\})', text, re.DOTALL))
    if matches:
        json_str = matches[-1].group(1)
    else:
        json_str = text
    # Clean common escaping issues inside strings (unescape only standard escapes)
    json_str = re.sub(r'\\(["\\/bfnrt])', r'\1', json_str)
    # Use lenient parsing: first attempt strict, then raw_decode for trailing data/commas
    try:
        return json.loads(json_str)
    except JSONDecodeError as e:
        if 'trailing comma' in str(e).lower() or 'extra data' in str(e).lower() or 'expecting' in str(e).lower():
            try:
                decoder = json.JSONDecoder()
                obj, _ = decoder.raw_decode(json_str)
                if isinstance(obj, dict):
                    return obj
            except JSONDecodeError:
                pass
        # Final fallback: try stripping trailing commas manually
        json_str = re.sub(r',\s*(}|])', r'\1', json_str)
        try:
            return json.loads(json_str)
        except JSONDecodeError:
            return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    # Split on newlines; emit ENTER for blank lines or after controls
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
        # Split long lines into max_chunk pieces without spurious ENTER on final piece
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
            if i + max_chunk < len(line):
                chunks.append('ENTER')
    # Ensure final ENTER if original ended with newline or control (but not after last chunk of non-newline payload)
    if payload.endswith(('\n', '\r')) or 'CTRL+C' in payload:
        if chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
            chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices, or missing deliverables."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and ('JSON' in str(last.get('error', '')) or 'Decode' in str(last.get('error', ''))):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns
    content = str(last.get('output', '')) + str(last.get('response', '')) + str(last.get('content', ''))
    content_lower = content.lower()
    if not content.strip() or 'traceback' in content_lower or 'error:' in content_lower:
        return False, "Zero commands or traceback detected"
    # Extract numeric score if present (e.g. 'score: 85' or 'score: 40')
    score = None
    score_match = re.search(r'score:\s*(\d+)', content, re.IGNORECASE)
    if score_match:
        try:
            score = int(score_match.group(1))
        except ValueError:
            pass
    # Gate logic for feasible/bound checks
    task_complete = proposed_finish.get('task_complete', False) if isinstance(proposed_finish, dict) else False
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0) if isinstance(proposed_finish, dict) else 0
    target_bound = proposed_finish.get('target_bound', 0) if isinstance(proposed_finish, dict) else 0
    if task_complete:
        if score is not None and score >= target_bound:
            return True, ""
        if consecutive_rejections >= 3:
            return False, "Suboptimal solution notice detected"
        if 'suboptimal' in content_lower or 'feasib' in content_lower or 'bound' in content_lower:
            return False, "Suboptimal solution notice detected"
    # Block on missing deliverable patterns (more precise)
    deliverable_keywords = ["result.json", "deliverable", "file", "missing", "register"]
    if any(kw in content_lower for kw in deliverable_keywords) and any(neg in content_lower for neg in ['not found', 'missing', 'absent', 'no ' + kw for kw in ['result', 'deliverable', 'file']]):
        return False, "Missing registered deliverable"
    # Block on voice/caller speaking patterns (turn-taking)
    voice_keywords = ["caller", "speak", "speaking", "silence", "turn", "hang"]
    if any(kw in content_lower for kw in voice_keywords) and ('speaking' in content_lower or 'turn' in content_lower or 'hang' in content_lower):
        return False, "Voice block while caller speaking"
    # Check proposed_finish for explicit rejection signals
    if proposed_finish and isinstance(proposed_finish, dict):
        if proposed_finish.get('done') is False or proposed_finish.get('success') is False:
            return False, "Proposed finish is not successful"
    return True, ""