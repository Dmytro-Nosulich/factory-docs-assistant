"""The agent's inline citations (S3-09): parsing, what the request returned, and every kind of
error. Plain data; no index and no model calls."""

import json

from factory_docs.agent_citations import Seen, check_agent_citations, flag_line, seen_sources

FLASH = "Flammpunkt: Nicht anwendbar\nPrüfverfahren: keine Angabe"
SEEN = Seen(
    chunks={"D033-s-0012": FLASH, "D033-s-0013": "Zündtemperatur: 400 °C"},
    records=frozenset({"D038", "D001"}),
)


def result(content: dict | str, status: str = "ok", name: str = "search_corpus") -> dict:
    text = content if isinstance(content, str) else json.dumps(content)
    return {"name": name, "status": status, "content": text}


def test_a_chunk_citation_with_a_quote_from_its_text_passes():
    check = check_agent_citations(
        'Not applicable [D033-s-0012 "Flammpunkt: Nicht anwendbar"].', SEEN
    )
    assert check.errors == [] and check.chunks == ["D033-s-0012"] and check.cited


def test_whitespace_in_the_quote_does_not_matter_but_case_does_as_in_stage_2():
    answer = 'See [D033-s-0012 "Flammpunkt:   Nicht anwendbar Prüfverfahren"].'
    assert check_agent_citations(answer, SEEN).errors == []
    assert check_agent_citations(answer.replace("Flamm", "flamm"), SEEN).errors


def test_curly_quotes_and_a_colon_are_accepted():
    answer = "See [D033-s-0012: “Zündtemperatur: 400 °C”] (wrong chunk) and [D033-s-0013 “400 °C”]."
    check = check_agent_citations(answer, SEEN)
    assert check.chunks == ["D033-s-0012", "D033-s-0013"]
    assert check.errors == [
        "citation 1 [D033-s-0012]: the quote is not in chunk D033-s-0012: 'Zündtemperatur: 400 °C'"
    ]


def test_a_chunk_that_was_not_returned_in_this_request_fails():
    check = check_agent_citations('X [D099-s-0001 "anything"].', SEEN)
    assert check.errors == [
        "citation 1 [D099-s-0001]: chunk D099-s-0001 is not in the tool results of this request"
    ]


def test_a_chunk_cited_without_a_quote_fails():
    check = check_agent_citations("Not applicable [D033-s-0012].", SEEN)
    assert check.errors == [
        'citation 1 [D033-s-0012]: no quote; write [D033-s-0012 "words copied from the chunk"]'
    ]


def test_a_chunk_id_outside_a_citation_cannot_be_checked_and_fails():
    check = check_agent_citations('See [D033-s-0012 "x", D033-s-0013 "y"] and D033-s-0013.', SEEN)
    assert check.errors == [
        "citation 1 [D033-s-0012]: several chunks in one citation; write each as its own "
        '[chunk_id "quote"]',
        "chunk D033-s-0013 is named outside a citation; write each citation on its own as "
        '[D033-s-0013 "words copied from the chunk"]',
    ]


def test_registry_records_pass_only_when_a_registry_result_listed_them():
    assert check_agent_citations("Nitrogen [D038], also [D001, D038].", SEEN).errors == []
    check = check_agent_citations("Lubricant [D033].", SEEN)
    assert check.records == ["D033"]
    assert check.errors == [
        "citation 1 [D033]: record D033 is not in any SDS registry result of this request; "
        'cite a document chunk as [chunk_id "quote"] instead'
    ]


def test_an_answer_without_citations_has_nothing_to_check():
    check = check_agent_citations("Hello! Ask me about the documents.", SEEN)
    assert check.errors == [] and not check.cited


def test_seen_sources_takes_ok_results_only_and_read_chunk_neighbours_too():
    steps = [
        {
            "tool_results": [
                result({"hits": [{"chunk_id": "D033-s-0012", "text": FLASH, "score": 1.0}]}),
                result(
                    {
                        "chunk_id": "D033-s-0012",
                        "chunks": [
                            {"chunk_id": "D033-s-0011", "text": "Siedepunkt: 100 °C"},
                            {"chunk_id": "D033-s-0013", "text": "Zündtemperatur: 400 °C"},
                        ],
                    },
                    name="read_chunk",
                ),
            ]
        },
        {
            "tool_results": [
                result({"records": [{"doc_id": "D038"}], "withheld": 0}, name="find_by_cas"),
                result({"error": "access_denied", "message": "D054"}, status="access_denied"),
                result("not json"),
            ]
        },
    ]
    seen = seen_sources(steps)
    assert set(seen.chunks) == {"D033-s-0011", "D033-s-0012", "D033-s-0013"}
    assert seen.records == {"D038"}
    answer = 'Boiling point 100 °C [D033-s-0011 "Siedepunkt: 100 °C"], nitrogen [D038].'
    assert check_agent_citations(answer, seen).errors == []


def test_the_flag_line_lists_at_most_five_errors():
    line = flag_line([f"e{i}" for i in range(7)])
    assert line == (
        "Unverified citations (the check in code failed): e0; e1; e2; e3; e4; and 2 more."
    )
