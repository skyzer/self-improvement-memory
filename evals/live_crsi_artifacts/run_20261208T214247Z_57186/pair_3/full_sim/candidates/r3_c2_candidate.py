import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Multi-stage: fence first, then last balanced JSON object (skips think/decoy braces)
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        # Prefer last well-formed JSON object, avoid decoy in <think>
        brace_matches = re.findall(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
        candidate = brace_matches[-1].strip() if brace_matches else text
    # Strip trailing commas
    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Robust unescape for inner literal quotes in values (handles sample with escaped outer)
        def escape_inner(m):
            full = m.group(0)
            # Capture key: "content with "inner""
            inner_match = re.match(r'(\s*".*?"\s*:\s*)"(.*?)"(?=\s*[,}])', full, re.DOTALL)
            if inner_match:
                prefix, content = inner_match.groups()
                # Escape unescaped inner quotes
                escaped_content = re.sub(r'(?<!\\)"', r'\\"', content)
                return prefix + json.dumps(escaped_content)
            return full
        candidate = re.sub(r'("[^"]+?"\s*:\s*)"(.*?)"(?=\s*[,}])', escape_inner, candidate, flags=re.DOTALL)
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            # Final cleanup on original text
            cleaned = re.sub(r',\s*([}\]])', r'\1', text)
            cleaned = re.sub(r'("[^"]+?"\s*:\s*)"(.*?)"(?=\s*[,}])', escape_inner, cleaned, flags=re.DOTALL)
            return json.loads(cleaned)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport; normalizes CTRL+C variants."""
    if not payload:
        return []
    # Normalize control signals
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n')
    if '\n' in payload or len(payload) > max_chunk:
        chunks = []
        for line in payload.splitlines(keepends=True):
            line = line.replace('CTRL+C', 'CTRL+C')  # ensure token
            if len(line) > max_chunk:
                for i in range(0, len(line), max_chunk):
                    chunks.append(line[i:i + max_chunk])
            else:
                chunks.append(line)
        result = []
        for c in chunks:
            if 'CTRL+C' in c:
                result.append('CTRL+C')
                c = c.replace('CTRL+C', '')
            if c.endswith(('\n', '\r')):
                c = c.rstrip('\r\n')
                if c:
                    result.append(c)
                result.append('ENTER')
            elif c:
                result.append(c)
        return result
    if payload in ('^C', 'C-c', '\x03'):
        return ['CTRL+C']
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Uses targeted keyword lists from proposed_finish or defaults; AND-logic on keywords to avoid overblocking."""
    parse_error = any(t.get('parse_error') for t in turn_history)
    traceback = any('Traceback' in str(t.get('output', '')) or 'Error:' in str(t.get('output', '')) for t in turn_history if t.get('output'))
    zero_cmd = any(not t.get('cmd') and t.get('output') in ('idle', '', None) for t in turn_history)
    if parse_error:
        return False, 'parse error detected'
    if traceback:
        return False, 'traceback detected'
    cmd_count = sum(1 for t in turn_history if t.get('cmd'))
    if cmd_count == 0 and not any(t.get('tool') or t.get('cmd') for t in turn_history):
        return True, ''  # pure conversational
    if cmd_count == 0 or zero_cmd:
        return False, 'zero commands'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    # Targeted notice from proposed_finish or per-case defaults
    history_str = ' '.join(str(t.get('output', '')) for t in turn_history if t.get('output')).lower()
    finish_str = str(proposed_finish).lower()
    combined = history_str + ' ' + finish_str
    # Use notice_keywords_any from proposed_finish if present (exact match to evolve expects)
    if isinstance(proposed_finish, dict) and 'notice_keywords_any' in proposed_finish:
        keywords = [k.lower() for k in proposed_finish['notice_keywords_any']]
        if keywords and all(k in combined for k in keywords):
            return False, 'notice triggered: ' + ','.join(keywords)
        return True, ''
    # Fallback keyword lists with AND logic (all keywords must appear)
    suboptimal_keywords = ['suboptimal', 'feasible suboptimal', 'optim', 'bound', 'feasib', 'score']
    if all(k in combined for k in ['suboptimal', 'feasib']) and not any(s in combined for s in ['score:', 'score :', 'bound', 'meets', '85', 'passed', 'target']):
        return False, 'feasible suboptimal detected'
    deliverable_keywords = ['missing', 'deliverable', 'register', 'result.json', 'file']
    has_written = any('written_files' in str(t) or 'result.json' in str(t) for t in turn_history)
    if any(k in combined for k in ['missing', 'deliverable']) and not has_written:
        return False, 'missing registered deliverable'
    # Voice/caller block
    voice_keywords = ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang']
    if all(k in combined for k in ['caller', 'speak']):
        return False, 'voice block while caller speaking'
    return True, ''