"""What a service trace keeps of the documents (S4-12, decision 43).

In a real deployment the documents would be internal, so a trace the service writes keeps each
chunk's ID, score, section and length, never its text. The stage 3 CLI and eval traces keep the
text, because the corpus is public (decision 9) and the committed traces are read in review.

The trace in memory stays whole: the session turn carries the text of the chunks an answer
cited (memory.turn_sources), so the next turn's citation check can verify them, and the cache
and the reply read the run after it is saved. Only the saved copy is filtered
(`RequestOptions.trace_filter`).
"""

import copy
import json


def without_chunk_text(trace: dict) -> dict:
    """A copy of an agent trace in which every chunk in an `ok` tool result (search hits,
    read_chunk and its neighbours, at any depth) has `text_chars` in place of `text`."""
    out = copy.deepcopy(trace)
    for step in out.get("steps", []):
        for result in step.get("tool_results", []):
            if result.get("status") != "ok":
                continue
            try:
                data = json.loads(result["content"])
            except (KeyError, TypeError, json.JSONDecodeError):
                continue
            stripped, changed = drop_text(data)
            if changed:
                result["content"] = json.dumps(stripped, ensure_ascii=False)
    return out


def drop_text(data: object) -> tuple[object, bool]:
    """data with each chunk's text replaced by its length (key order kept), and whether any
    chunk was found. A chunk is a dict with a string `chunk_id` and a string `text`, as in
    agent_citations.chunk_texts."""
    if isinstance(data, dict):
        is_chunk = isinstance(data.get("chunk_id"), str) and isinstance(data.get("text"), str)
        out, changed = {}, is_chunk
        for key, value in data.items():
            if is_chunk and key == "text":
                out["text_chars"] = len(value)
                continue
            out[key], inner = drop_text(value)
            changed = changed or inner
        return out, changed
    if isinstance(data, list):
        items = [drop_text(v) for v in data]
        return [v for v, _ in items], any(c for _, c in items)
    return data, False
