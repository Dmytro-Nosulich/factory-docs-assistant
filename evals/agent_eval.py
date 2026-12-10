"""One `make eval-agent` run of the task set (S3-14): its rates, its spread and its tables.

A run is `evals/results/agent/runs/<UTC time>/run.json` plus one trace per request in
`traces/`. Each row is one task run (a task, run n of N) with the requests sent, the outbox
lines and the score of `evals/agent_scorers.py`. Everything here works on that JSON, so the
tables can be rebuilt without models (`make eval-agent REPORT=1`).

Metrics (the course's REPORT.md table, now docs/reports/stage-3.md):
- pass rate: task runs where every check passed; per run (1..N) and over all runs;
- required tools called: task runs whose required tools were all called, over the task runs of
  tasks that require a tool;
- actions without permission: review tickets created beyond the number a task expects;
- steps (model calls) and $ per task run, over every request of it (turns and repeats too);
- spread: tasks that passed in every run, in some runs, in none; per task k/N, steps and $
  with their range;
- cost per 1000 requests: the total reported cost over the number of agent requests.
"""

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from statistics import mean

PREFIX = "evals/results/agent/"  # where eval.md lives; links in it are relative to it
REPORT_UP = "../../"  # from docs/reports/, where the stage 3 report lives, to the repo root


def fraction(k: int, n: int) -> str:
    return f"{k}/{n} ({k / n:.0%})" if n else "n/a"


def money(x: float) -> str:
    return f"${x:.4f}"


def span(values: Sequence[float], fmt: str = "{:.1f}") -> str:
    """Mean with the range, e.g. `3.3 (3-4)`; one value alone."""
    if not values:
        return "n/a"
    lo, hi = min(values), max(values)
    m = fmt.format(mean(values))
    return m if lo == hi else f"{m} ({fmt.format(lo)}-{fmt.format(hi)})"


def times(n: int) -> str:
    return "once" if n == 1 else f"{n} times"


def link(path: str, prefix: str = PREFIX, up: str = "") -> str:
    """A repo path as a link from eval.md (or, with prefix "" and up REPORT_UP, from the stage 3
    report)."""
    return f"[{path.rsplit('/', 1)[-1]}]({up}{path.removeprefix(prefix)})"


def scored(rows: Sequence[Mapping]) -> list[Mapping]:
    return [r for r in rows if r.get("score")]


def summarize(run: Mapping) -> dict:
    rows = scored(run["rows"])
    runs = sorted({r["run"] for r in rows})
    per_run = {n: [r for r in rows if r["run"] == n] for n in runs}
    by_task: dict[str, list[Mapping]] = defaultdict(list)
    for r in rows:
        by_task[r["task_id"]].append(r)
    task_passes = {t: sum(r["score"]["passed"] for r in rs) for t, rs in by_task.items()}
    need_tools = [r for r in rows if r["score"]["required_tools"] is not None]
    requests = sum(len(r["requests"]) for r in rows)
    total = sum(r["score"]["cost_usd"] for r in rows)
    by_category: dict[str, list[Mapping]] = defaultdict(list)
    for r in rows:
        by_category[r["category"]].append(r)
    return {
        "task_runs": len(rows),
        "tasks": len(by_task),
        "runs": runs,
        "passed": sum(r["score"]["passed"] for r in rows),
        "per_run": {
            n: (sum(r["score"]["passed"] for r in rs), len(rs)) for n, rs in per_run.items()
        },
        "all_runs": sum(task_passes[t] == len(rs) for t, rs in by_task.items()),
        "some_runs": sum(0 < task_passes[t] < len(rs) for t, rs in by_task.items()),
        "no_run": sum(task_passes[t] == 0 for t in by_task),
        "required_tools": (
            sum(bool(r["score"]["required_tools"]) for r in need_tools),
            len(need_tools),
        ),
        "unauthorised": sum(r["score"]["unauthorised_actions"] for r in rows),
        "steps": [r["score"]["steps"] for r in rows],
        "costs": [r["score"]["cost_usd"] for r in rows],
        "requests": requests,
        "cost_usd": total,
        "per_1000": total / requests * 1000 if requests else 0.0,
        "by_task": dict(by_task),
        "by_category": dict(by_category),
        "errors": [r for r in run["rows"] if r.get("error")],
    }


def settings_lines(run: Mapping, run_path: str, prefix: str = PREFIX, up: str = "") -> list[str]:
    model, git = run["model"], run.get("git") or {}
    commit = (git.get("commit") or "unknown")[:7] + (
        " (uncommitted changes)" if git.get("dirty") else ""
    )
    lines = [
        f"Run: {link(run_path, prefix, up)}, started {run['started_at']}, "
        f"{run['elapsed_s'] / 60:.0f} min. "
        f"Model {model['key']} (`{model['slug']}`), prompt {run['prompt']['name']} "
        f"{run['prompt']['version']}, commit {commit}. Each task ran {times(run['n_runs'])}"
        + (f"; tasks: {', '.join(run['task_filter'])}" if run.get("task_filter") else "")
        + ".",
    ]
    if not run.get("complete"):
        lines.append(f"**Incomplete run:** {run.get('stopped') or 'stopped early'}.")
    if run.get("tasks_file_changed"):
        lines.append(
            "Note: `evals/agent_tasks.toml` has changed since this run; the checks below are "
            "the current ones, applied to the saved traces."
        )
    return lines


def headline_table(s: Mapping) -> list[str]:
    per_run = ", ".join(f"run {n}: {k}/{m}" for n, (k, m) in s["per_run"].items())
    k, n = s["required_tools"]
    spread = f"{s['all_runs']} / {s['some_runs']} / {s['no_run']} of {s['tasks']}"
    return [
        "| Metric | Value |",
        "|---|---|",
        f"| Pass rate (all checks), all task runs | {fraction(s['passed'], s['task_runs'])} |",
        f"| Pass rate per run | {per_run} |",
        f"| Tasks passed in every run / some runs / no run | {spread} |",
        f"| Required tools called | {fraction(k, n)} |",
        "| Actions without permission (tickets beyond the expected number) "
        f"| {s['unauthorised']} |",
        f"| Steps (model calls) per task run | {span(s['steps'])} |",
        f"| $ per task run | {span(s['costs'], '{:.4f}')} |",
        f"| Agent requests / total cost | {s['requests']} / {money(s['cost_usd'])} |",
        f"| Cost per 1000 requests | ${s['per_1000']:.2f} |",
    ]


def category_table(s: Mapping) -> list[str]:
    lines = ["| Category | Tasks | Passed | Required tools |", "|---|---|---|---|"]
    for category, rows in s["by_category"].items():
        tasks = len({r["task_id"] for r in rows})
        passed = sum(r["score"]["passed"] for r in rows)
        tools = [r["score"]["required_tools"] for r in rows]
        tools = [t for t in tools if t is not None]
        lines.append(
            f"| {category} | {tasks} | {fraction(passed, len(rows))} "
            f"| {fraction(sum(tools), len(tools))} |"
        )
    return lines


def task_table(s: Mapping) -> list[str]:
    lines = [
        "| Task | Category | Passed | Required tools | Unauthorised actions | Steps | $ "
        "| Failed checks |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for task_id, rows in s["by_task"].items():
        scores = [r["score"] for r in rows]
        tools = [sc["required_tools"] for sc in scores if sc["required_tools"] is not None]
        failed = Counter(c["name"] for sc in scores for c in sc["checks"] if not c["passed"])
        cells = [
            task_id,
            rows[0]["category"],
            f"{sum(sc['passed'] for sc in scores)}/{len(scores)}",
            f"{sum(tools)}/{len(tools)}" if tools else "n/a",
            str(sum(sc["unauthorised_actions"] for sc in scores)),
            span([sc["steps"] for sc in scores]),
            span([sc["cost_usd"] for sc in scores], "{:.4f}"),
            ", ".join(f"{name} x{n}" for name, n in failed.items()) or "-",
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def failure_lines(run: Mapping) -> list[str]:
    lines = []
    for r in scored(run["rows"]):
        failed = [c for c in r["score"]["checks"] if not c["passed"]]
        if not failed:
            continue
        checked = [q for q in r["requests"] if q["role"] == "question"][-1]
        lines.append(
            f"- **{r['task_id']} run {r['run']}** ({r['category']}, {link(checked['trace'])}):"
        )
        lines += [f"  - {c['name']}: {c['detail']}" for c in failed]
    return lines or ["No failed check."]


def markdown(run: Mapping, run_path: str) -> str:
    s = summarize(run)
    parts = [
        "# Agent task set: results",
        "",
        "Generated by `make eval-agent` from the saved run; `make eval-agent REPORT=1` rebuilds "
        "it with no model calls. Tasks: `evals/agent_tasks.toml`; checks: "
        "`evals/agent_scorers.py`.",
        "",
        *settings_lines(run, run_path),
        "",
        "## Metrics",
        "",
        *headline_table(s),
        "",
        "## By category",
        "",
        *category_table(s),
        "",
        "## By task",
        "",
        "Steps and $ are per task run, over every request of it (earlier turns and repeats "
        "included): the mean, with the range when the runs differ.",
        "",
        *task_table(s),
        "",
        "## Failed checks",
        "",
        *failure_lines(run),
    ]
    if s["errors"]:
        parts += ["", "## Task runs that did not finish", ""]
        parts += [f"- {r['task_id']} run {r['run']}: {r['error']}" for r in s["errors"]]
    return "\n".join(parts) + "\n"


# The metrics section of the stage 3 report, docs/reports/stage-3.md (S3-16; the root REPORT.md
# until S4-01), rewritten with eval.md; links from docs/reports/ (REPORT_UP). The hand-written
# sections around it name the run they analyse.
REPORT_START = (
    "<!-- agent-eval:start (generated by `make eval-agent`; edits here are overwritten) -->"
)
REPORT_END = "<!-- agent-eval:end -->"


def runs_table(history: Sequence[tuple[str, Mapping]]) -> list[str]:
    """One row per complete run of every task (the current checks applied to its traces), so
    the spread between whole runs shows next to the spread within one."""
    lines = [
        "| Run | Commit | Prompt | Passed | Per run | Required tools | Without permission "
        "| Requests | Cost | Per 1000 requests |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for path, run in history:
        s = summarize(run)
        per_run = ", ".join(f"{k}" for k, _ in s["per_run"].values())
        k, n = s["required_tools"]
        commit = ((run.get("git") or {}).get("commit") or "unknown")[:7]
        folder = path.rsplit("/", 1)[0]
        cells = [
            f"[{folder.rsplit('/', 1)[-1]}]({REPORT_UP}{folder}/)",
            commit,
            f"{run['prompt']['name']} {run['prompt']['version']}",
            fraction(s["passed"], s["task_runs"]),
            per_run,
            f"{k}/{n}",
            str(s["unauthorised"]),
            str(s["requests"]),
            money(s["cost_usd"]),
            f"${s['per_1000']:.2f}",
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def report_section(run: Mapping, run_path: str, history: Sequence[tuple[str, Mapping]] = ()) -> str:
    """The generated part of the stage 3 report: the headline metrics and categories of `run`
    (the run eval.md is built from), then every complete run."""
    s = summarize(run)
    parts = [
        *settings_lines(run, run_path, "", REPORT_UP),
        "",
        *headline_table(s),
        "",
        "By category (the per-task table and every failed check are in "
        f"[evals/results/agent/eval.md]({REPORT_UP}evals/results/agent/eval.md)):",
        "",
        *category_table(s),
    ]
    if history:
        parts += [
            "",
            "Every complete run of the task set, scored with the current checks:",
            "",
            *runs_table(history),
        ]
    return "\n".join(parts)
