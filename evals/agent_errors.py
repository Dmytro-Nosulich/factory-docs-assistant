"""The facts behind the stage 3 failure analysis (S3-16), from saved task-set runs. No model calls.

Works on a `make eval-agent` run (`run.json` and its traces). A task run is selected when one of
its checks failed (or it did not finish). For each one it shows what the checks expected and what
the agent did: every request's model steps (the first words the model wrote in each), its tool
calls with their arguments and statuses, the stop reason, the citation status, the long-term
memory shown and written, the detected answer language and the start of the answer. It also
counts, for every failing task, how often it passed in each complete run, so a failure can be
read as constant or as run-to-run variation.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from evals.agent_scorers import language_text
from factory_docs.language import detect

ANSWER_CHARS = 400  # start of the answer shown per failed task run
TEXT_CHARS = 120  # first words of a model step


@dataclass(frozen=True)
class RunPasses:
    """One complete run: its folder name and, per task, (passed, task runs)."""

    stamp: str
    passes: dict[str, tuple[int, int]]


def selected(row: Mapping) -> bool:
    """A task run that did not finish, or with at least one failed check."""
    return bool(row.get("error")) or not row["score"]["passed"]


def failed_rows(run: Mapping) -> list[Mapping]:
    return [r for r in run["rows"] if selected(r)]


def task_passes(run: Mapping) -> dict[str, tuple[int, int]]:
    """Per task: task runs passed, task runs scored (a run that did not finish counts as failed)."""
    out: dict[str, tuple[int, int]] = {}
    for r in run["rows"]:
        k, n = out.get(r["task_id"], (0, 0))
        ok = not r.get("error") and r["score"]["passed"]
        out[r["task_id"]] = (k + ok, n + 1)
    return out


def one_line(text: str, limit: int) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def answer_language(answer: str) -> str:
    """The language the scorers detect (citations and the flag line removed)."""
    return detect(language_text(answer or "")) or "unknown"


def step_lines(trace: Mapping) -> list[str]:
    """Each model step: its kind, the first words it wrote, and its tool calls."""
    lines = []
    for step in trace.get("steps", []):
        text = (step.get("call") or {}).get("content") or ""
        words = f' "{one_line(text, TEXT_CHARS)}"' if text.strip() else ""
        lines.append(f"    step {step['step']} {step['kind']}{words}")
        for r in step.get("tool_results", []):
            lines.append(f"      {r['name']} {one_line(r['arguments'], 100)} -> {r['status']}")
    return lines


def memory_line(trace: Mapping) -> str:
    memory = trace.get("memory") or {}
    long_term = memory.get("long_term") or {}
    facts = ", ".join(f"{f['key']}={f['value']}" for f in long_term.get("facts_shown", []))
    writes = ", ".join(
        f"{w.get('key')}={w.get('value')} ({w.get('action')})" for w in memory.get("writes", [])
    )
    corrections = len(long_term.get("corrections_shown", []))
    return (
        f"    memory: facts shown {facts or 'none'}; corrections shown {corrections}; "
        f"writes {writes or 'none'}"
    )


def request_lines(role: str, trace_path: str, trace: Mapping) -> list[str]:
    totals = trace.get("totals") or {}
    citations = (trace.get("citations") or {}).get("status", "n/a")
    lines = [
        f"  {role}: {trace_path}",
        f"    stop {trace.get('stop_reason')}, citations {citations}, "
        f"{totals.get('model_calls', 0)} model calls, ${totals.get('cost_usd', 0.0):.4f}",
        *step_lines(trace),
    ]
    if trace.get("memory"):
        lines.append(memory_line(trace))
    answer = trace.get("answer") or ""
    lines.append(f"    answer ({answer_language(answer)}): {one_line(answer, ANSWER_CHARS)}")
    return lines


def row_lines(row: Mapping, traces: Mapping[str, Mapping], question: str) -> list[str]:
    lines = [f"{row['task_id']} run {row['run']} ({row['category']}): {question}"]
    if row.get("error"):
        return lines + [f"  did not finish: {row['error']}"]
    lines += [
        f"  FAILED {c['name']}: {c['detail']}" for c in row["score"]["checks"] if not c["passed"]
    ]
    for q in row["requests"]:
        lines += request_lines(q["role"], q["trace"], traces[q["trace"]])
    return lines


def history_lines(task_ids: Sequence[str], history: Sequence[RunPasses]) -> list[str]:
    """For every failing task, passed / task runs in each complete run."""
    if not history:
        return []
    lines = ["Failing tasks in every complete run (passed / task runs):"]
    header = "| Task | " + " | ".join(h.stamp for h in history) + " |"
    lines += [header, "|---|" + "---|" * len(history)]
    for task_id in task_ids:
        cells = []
        for h in history:
            k, n = h.passes.get(task_id, (0, 0))
            cells.append(f"{k}/{n}" if n else "-")
        lines.append(f"| {task_id} | " + " | ".join(cells) + " |")
    return lines


def format_failures(
    run: Mapping,
    run_path: str,
    questions: Mapping[str, str],
    traces: Mapping[str, Mapping],
    history: Sequence[RunPasses] = (),
) -> str:
    rows = failed_rows(run)
    task_ids = list(dict.fromkeys(r["task_id"] for r in rows))
    total = len(run["rows"])
    lines = [
        f"Run {run_path}: {len(rows)} of {total} task runs failed a check "
        f"({len(task_ids)} tasks: {', '.join(task_ids) or 'none'}).",
        "",
    ]
    for row in rows:
        lines += row_lines(row, traces, questions.get(row["task_id"], "?"))
        lines.append("")
    lines += history_lines(task_ids, history)
    return "\n".join(lines).rstrip() + "\n"


def load_traces(run: Mapping, read) -> dict[str, Mapping]:
    """Every trace of the selected task runs, by its repo path; `read(path) -> str`."""
    return {
        q["trace"]: json.loads(read(q["trace"]))
        for r in failed_rows(run)
        for q in r.get("requests", [])
    }
