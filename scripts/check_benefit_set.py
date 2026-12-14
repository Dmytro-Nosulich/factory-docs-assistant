"""Check the benefit questions evals/benefit_set.toml (S5-02).

The file validates (answerable only, IDs B01, ..., unique), and no question or evidence quote
repeats one of the other eval sets. Every label is grounded in the corpus by the test-set checks:
the evidence quote is in its document and in a chunk of every collection, and every key fact is in
an evidence quote. The labels are not printed, so the person who times themselves can run it.

Usage: uv run python scripts/check_benefit_set.py
Exits with status 1 if the file has a problem.
"""

import sys
from collections import Counter

from factory_docs.benefit import BENEFIT_SET, load_benefit_set
from factory_docs.config import ROOT, load_config
from factory_docs.corpus import in_scope
from factory_docs.index import load_chunks
from factory_docs.retrieval_gold import load_documents
from factory_docs.test_set import check_question, superseded_by


def main() -> None:
    try:
        questions = load_benefit_set()
    except ValueError as error:
        print(error)
        sys.exit(1)

    config = load_config()
    collections = {
        name: load_chunks(ROOT / path) for name, path in config.index.collections.items()
    }
    restricted = {doc for docs in config.registry.restricted.values() for doc in docs}
    wanted = {e.doc_id for q in questions for e in q.evidence}
    documents = load_documents(wanted & {c.doc_id for cs in collections.values() for c in cs})
    newer = superseded_by(in_scope())

    failed = 0
    for question in questions:
        check = check_question(question, documents, collections, newer)
        problems = [
            f"evidence {e.number} ({e.evidence.doc_id}): {p}"
            for e in check.evidence
            for p in e.problems
        ] + check.problems
        docs = {e.doc_id for e in question.evidence}
        problems += [f"{doc} is restricted" for doc in sorted(docs & restricted)]
        if not problems:
            print(f"{question.id} ({question.language}): OK")
            continue
        failed += 1
        print(f"{question.id} ({question.language}): problems")
        for problem in problems:
            print(f"  {problem}")

    languages = Counter(q.language for q in questions)
    print(
        f"\n{len(questions)} questions; languages: "
        + ", ".join(f"{lang} {n}" for lang, n in languages.most_common())
    )
    print(
        f"{len(questions) - failed} of {len(questions)} questions OK "
        f"({BENEFIT_SET.relative_to(ROOT)})"
    )
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
