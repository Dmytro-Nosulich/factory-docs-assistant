"""Check the agent task set evals/agent_tasks.toml (S3-13).

The file validates (fields match each category; faults, tools, groups and memory keys exist; IDs
are unique; no question repeats a stage 2 tuning question), has at least 15 tasks, every category
and every fault kind. Every task's labels are grounded: evidence passes the gold-set checks,
registry checks get the expected reply from the SDS registry (in process, free), every key fact
is in an evidence quote or a listed record, every cited document is evidence or a listed record,
and absent terms are in no chunk. No model call.

Usage: uv run python scripts/check_agent_tasks.py
Exits with status 1 if the file has a problem. Needs `make ingest` and `make registry` first.
"""

import sys
from collections import Counter
from contextlib import ExitStack

from factory_docs.agent_tasks import (
    AGENT_TASKS,
    check_task,
    coverage_problems,
    load_agent_tasks,
    registry_caller,
)
from factory_docs.config import ROOT, load_config
from factory_docs.index import load_chunks
from factory_docs.registry import RegistryService, database_path, shown
from factory_docs.retrieval_gold import load_documents


def main() -> None:
    config = load_config()
    try:
        tasks = load_agent_tasks(config)
    except ValueError as error:
        print(error)
        sys.exit(1)
    if not database_path(config).is_file():
        sys.exit(f"no registry at {shown(database_path(config))}; build it with `make registry`")

    collections = {
        name: load_chunks(ROOT / path) for name, path in config.index.collections.items()
    }
    indexed = {chunk.doc_id for chunks in collections.values() for chunk in chunks}
    documents = load_documents({e.doc_id for t in tasks for e in t.evidence} & indexed)

    failed = 0
    with ExitStack() as stack:
        services: dict[tuple[str, ...], RegistryService] = {}

        def service_for(groups: tuple[str, ...]) -> RegistryService:
            if groups not in services:
                services[groups] = RegistryService.open(config, groups=list(groups))
                stack.callback(services[groups].close)
            return services[groups]

        call = registry_caller(service_for)
        all_groups = sorted(config.registry.groups())
        for task in tasks:
            check = check_task(
                task, documents, collections, call, config.registry.caller_groups, all_groups
            )
            setup = ", ".join(
                part
                for part in (
                    task.faults and f"faults {task.faults}",
                    task.confirm == "yes" and "confirm yes",
                    task.groups and f"groups {','.join(task.groups)}",
                    task.repeat > 1 and f"repeat {task.repeat}",
                    task.turns and f"{len(task.turns)} earlier turns",
                    task.memory and f"{len(task.memory)} seeded",
                )
                if part
            )
            head = f"{task.id} {task.category.value}" + (f" [{setup}]" if setup else "")
            if check.ok:
                print(f"{head}: OK")
                continue
            failed += 1
            print(f"{head}: problems")
            for problem in check.evidence_problems + check.problems:
                print(f"  {problem}")

    coverage = coverage_problems(tasks)
    for problem in coverage:
        print(f"set: {problem}")

    categories = Counter(t.category.value for t in tasks)
    print(f"\n{len(tasks)} tasks: " + ", ".join(f"{c} {n}" for c, n in categories.items()))
    print(f"{len(tasks) - failed} of {len(tasks)} tasks OK ({AGENT_TASKS.relative_to(ROOT)})")
    sys.exit(1 if failed or coverage else 0)


if __name__ == "__main__":
    main()
