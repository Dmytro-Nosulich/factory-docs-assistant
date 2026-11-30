"""Print what the agent remembers (S3-11): the long-term facts and, with --session, a dialog.

Usage: uv run python scripts/memory.py [--session NAME] [--memory-dir PATH]
Long-term: every entry of `[memory] dir`/long_term.json with its kind, source, created and
expiry dates, and for a correction (S3-12, `make feedback`) the question it is about. Loading
the store drops expired entries, as the agent does, and this lists them.
Session: its summary (the folded turns), and each kept turn with its question, the start of its
answer, and the sources it carries. Free: no model calls.
"""

import argparse
from pathlib import Path

from factory_docs.config import load_config
from factory_docs.memory import LONG_TERM, LongTermStore, load_session, memory_dir_for, shown

ANSWER_CHARS = 200


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--session", help="also print this dialog")
    parser.add_argument("--memory-dir", type=Path, help="default: [memory] dir")
    args = parser.parse_args()
    config = load_config()
    memory_dir = memory_dir_for(config, args.memory_dir)

    store = LongTermStore(memory_dir / LONG_TERM)
    print(f"Long-term memory: {shown(store.path)} ({len(store.entries)} entries)")
    for e in store.dropped:
        print(f"  expired and dropped now: {e.key} = {e.value} (expired {e.expires_at})")
    for e in store.entries:
        where = ", ".join(f"{k} {v}" for k, v in e.source.items() if v is not None)
        print(f"  {e.key} = {e.value}  [{e.kind}; stored {e.created_at}; expires {e.expires_at}]")
        print(f"    source: {where or 'none'}")
        if e.about:
            print(f"    about: {e.about.get('question')!r}, answer {e.about.get('answer_start')!r}")
    if not args.session:
        return
    try:
        session = load_session(memory_dir, args.session)
    except ValueError as e:
        parser.error(f"--session: {e}")
    if not session.path.exists():
        print(f"\nSession {args.session}: no file yet ({shown(session.path)})")
        return
    print(
        f"\nSession {session.name}: {shown(session.path)}, started {session.created_at}, "
        f"{len(session.turns)} turns kept, {session.folded} folded"
    )
    print(f"Summary: {session.summary or '(none)'}")
    for t in session.turns:
        answer = t.answer if len(t.answer) <= ANSWER_CHARS else t.answer[:ANSWER_CHARS] + " ..."
        chunks, records = list(t.sources.get("chunks", {})), t.sources.get("records", [])
        print(f"\nTurn {t.n} ({t.at}, {t.stop_reason}; trace {t.trace})")
        print(f"  User: {t.question}")
        print(f"  Agent: {answer}")
        print(f"  Carries: {', '.join(chunks + records) or 'no sources'}")


if __name__ == "__main__":
    main()
