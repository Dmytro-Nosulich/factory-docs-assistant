"""Rate an earlier answer of the agent, and correct it (S3-12).

Usage: uv run python scripts/feedback.py (--session NAME [--turn N] | --trace PATH)
       --rating up|down [--correction "..."] [--memory-dir PATH]
The answer is the newest kept turn of a session (or turn N), or the request of a trace file
(`make agent` prints its path). Every rating is logged to `[memory] dir`/feedback.jsonl. A down
rating is also stored in long-term memory as a correction for that question (replacing an older
one for the same question), and the agent sees it on later requests until it expires. An up
rating is logged only. Free: no model calls (factory_docs.feedback).
"""

import argparse
from pathlib import Path

from factory_docs.config import ROOT, load_config
from factory_docs.feedback import (
    LOG,
    RATINGS,
    FeedbackError,
    record_feedback,
    session_target,
    trace_target,
)
from factory_docs.memory import LONG_TERM, LongTermStore, memory_dir_for, shown


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--session", help="rate the newest kept turn of this dialog")
    target.add_argument("--trace", type=Path, help="rate the request of this trace file")
    parser.add_argument("--turn", type=int, help="with --session: rate this turn instead")
    parser.add_argument("--rating", required=True, choices=RATINGS)
    parser.add_argument("--correction", help="with --rating down: what was wrong, in your words")
    parser.add_argument("--memory-dir", type=Path, help="default: [memory] dir")
    args = parser.parse_args()
    if args.turn is not None and not args.session:
        parser.error("--turn goes with --session")

    config = load_config()
    memory_dir = memory_dir_for(config, args.memory_dir)
    trace = args.trace if args.trace is None or args.trace.is_absolute() else ROOT / args.trace
    try:
        chosen = (
            session_target(memory_dir, args.session, args.turn)
            if args.session
            else trace_target(trace)
        )
        store = LongTermStore(memory_dir / LONG_TERM)
        record = record_feedback(
            store, memory_dir / LOG, chosen, args.rating, args.correction, config
        )
    except (FeedbackError, ValueError) as e:
        raise SystemExit(f"Feedback not recorded: {e}") from e

    where = ", ".join(f"{k} {v}" for k, v in chosen.source.items() if v is not None)
    print(f"Rated {args.rating}: {where}")
    print(f"  Question: {chosen.question}")
    print(f"  Answer: {record['answer_start']}")
    stored = record["stored"]
    if stored:
        what = record["correction"] or "(no correction text: shown as rated wrong)"
        print(f"  Correction: {what}")
        was = (
            f", replacing {stored['previous_value']!r}"
            if stored["previous_value"] is not None
            else ""
        )
        print(
            f"Long-term memory: {stored['action']} {stored['key']} until "
            f"{stored['expires_at'][:10]}{was} ({shown(store.path)})"
        )
    else:
        print("Long-term memory: unchanged (an up rating is logged only)")
    print(f"Logged to {shown(memory_dir / LOG)}")


if __name__ == "__main__":
    main()
