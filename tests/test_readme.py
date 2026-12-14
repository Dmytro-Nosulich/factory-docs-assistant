"""README.md (S3-18): every link, anchor, repo path and make target it names exists.

- A relative link names a file in the repo; an `#anchor` (in the README or in a linked Markdown
  file) names one of that file's headings, slugged as GitHub does.
- A backticked repo path (it has a `/` and starts with a top-level entry of the repo, or with
  `factory_docs/`) exists, or git ignores it (run output such as `results/agent/traces/`).
  Placeholders (`<run_id>`) are skipped; a `*` is a glob that must match something.
- Every `make <target>` in inline code or in a code block is a Makefile target.

S4-24 adds:
- the API reference table (between `<!-- api-routes -->` markers) names exactly the routes of the
  FastAPI app, each with its method;
- every README section that another file names in quotes (`README "Run with Docker"`, `README,
  "Alert: ..."`, `README section "..."`) is a README heading, so renaming one breaks this test;
- the variables the README tells you to put into `.env` are exactly those of `.env.example`.

S5-01 adds: the corpus facts in "The problem and the user" (SDS count, languages, pages) are
recomputed from `data/manifest.csv`, and its D067 quote is in the committed chunk it cites.
S5-02 adds: its benefit numbers are recomputed from the committed benefit files.
S5-03 adds: every number in "Why AI, and not a simpler tool" is recomputed from its source: the
retrieval run, the BM25 tokenizer (the R08 example), the final stage 2 and benefit runs split by
question and document language (`data/manifest.csv`), the final agent eval, and the stage 1 run
the registry is built from.
S5-04 moves that text to "Why AI: the evidence" and adds a product-level top:
- the top sections come first, in the order of decision 46, and their prose fits 10 minutes;
- the "Why AI" summary on top states the same numbers, recomputed from the same sources;
- "One question, one answer" is B07, run 2 of the committed benefit run, copied unchanged, and its
  citations, section and page match the committed chunk;
- every item of "Known limits (all stages)" links its detail.
S5-05 adds "One request through every layer", the first detail section: its step table,
waterfalls, metric lines, job lines and every number are copied from the committed
`make walkthrough` run and its traces.
"""

import csv
import json
import re
import statistics
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
FENCE = re.compile(r"^```.*?^```", flags=re.M | re.S)


@pytest.fixture(scope="module")
def text() -> str:
    return README.read_text(encoding="utf-8")


def slug(heading: str) -> str:
    """GitHub's heading anchor: lowercase, drop punctuation but keep `-` and `_`, spaces to `-`."""
    heading = heading.replace("`", "").strip().lower()
    heading = re.sub(r"[^\w\- ]", "", heading)
    return heading.replace(" ", "-")


def anchors(markdown: str) -> set[str]:
    seen: dict[str, int] = {}
    out = set()
    for heading in re.findall(r"^#{1,6} (.+)$", FENCE.sub("", markdown), flags=re.M):
        base = slug(heading)
        n = seen.get(base, 0)
        seen[base] = n + 1
        out.add(base if n == 0 else f"{base}-{n}")
    return out


def links(markdown: str) -> list[str]:
    return [t for t in re.findall(r"\]\(([^)\s]+)\)", markdown) if not t.startswith("http")]


def make_targets() -> set[str]:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    return set(re.findall(r"^([a-z][a-z0-9-]*):", makefile, flags=re.M))


def ignored(path: str) -> bool:
    """Git ignores the path as a file or as a directory. A pattern such as `data/registry/`
    matches directories only, and git cannot tell that a path missing from a fresh checkout
    (CI) is a directory unless it ends in `/`."""
    for candidate in (path, path + "/"):
        command = ["git", "check-ignore", "-q", candidate]
        if subprocess.run(command, cwd=ROOT, capture_output=True).returncode == 0:
            return True
    return False


def test_every_relative_link_and_anchor_resolves(text):
    found = links(text)
    assert len(found) > 10
    bad = []
    for target in found:
        file, _, anchor = target.partition("#")
        path = ROOT / file if file else README
        if not path.exists():
            bad.append(target)
        elif anchor and anchor not in anchors(path.read_text(encoding="utf-8")):
            bad.append(target)
    assert bad == []


def repo_paths(markdown: str) -> list[str]:
    top = {p.name for p in ROOT.iterdir()} | {"factory_docs"}
    out = []
    for token in re.findall(r"`([^`\s]+)`", FENCE.sub("", markdown)):
        token = token.split("#")[0].rstrip("/")
        if "/" not in token or "<" in token or token.startswith("http"):
            continue
        if token.split("/")[0] in top:
            out.append(token)
    return out


def test_every_backticked_repo_path_exists_or_is_ignored(text):
    paths = repo_paths(text)
    assert len(paths) > 20
    missing = []
    for p in paths:
        candidates = [ROOT / p, ROOT / "src" / p]
        if "*" in p:
            if not any(any(ROOT.glob(c.relative_to(ROOT).as_posix())) for c in candidates):
                missing.append(p)
        elif not any(c.exists() for c in candidates) and not ignored(p):
            missing.append(p)
    assert missing == []


def named_make_targets(markdown: str) -> set[str]:
    inline = re.findall(r"`make ([a-z][a-z0-9-]*)", markdown)
    fenced = [
        m
        for block in FENCE.findall(markdown)
        for m in re.findall(r"^make ([a-z][a-z0-9-]*)", block, flags=re.M)
    ]
    return set(inline) | set(fenced)


def test_every_named_make_target_exists(text):
    named = named_make_targets(text)
    assert len(named) > 20
    assert sorted(named - make_targets()) == []


def test_slug_matches_github_for_the_headings_we_link():
    assert slug("Stage 2: cited question answering (RAG) and evals in CI") == (
        "stage-2-cited-question-answering-rag-and-evals-in-ci"
    )
    assert slug("Our MCP server, and why MCP and not plain function calling") == (
        "our-mcp-server-and-why-mcp-and-not-plain-function-calling"
    )


# S4-24


def api_table(markdown: str) -> set[tuple[str, str]]:
    block = markdown.split("<!-- api-routes -->", 1)[1].split("<!-- /api-routes -->", 1)[0]
    return set(re.findall(r"^\| `(GET|POST|PUT|PATCH|DELETE) (/[^`]*)` \|", block, flags=re.M))


def app_routes() -> set[tuple[str, str]]:
    from fastapi.routing import APIRoute

    from factory_docs.service.app import create_app

    app = create_app(api_keys={"demo": "x" * 32})
    return {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods - {"HEAD"}
    }


def test_the_api_table_names_exactly_the_routes_of_the_app(text):
    documented = api_table(text)
    assert len(documented) >= 12
    assert documented == app_routes()


NAMED_SECTION = re.compile(r'README(?:\.md)?,?\s+(?:section\s+|the paragraph\s+)?"([^"]+)"')
NAMING_FILES = ["REPORT.md", "Makefile", "compose.yaml", "monitoring/*.yml"]


def named_sections() -> dict[str, set[str]]:
    """Section names quoted after "README" in other files; a `#` comment that continues on the
    next line is joined first."""
    out: dict[str, set[str]] = {}
    for pattern in NAMING_FILES:
        for path in sorted(ROOT.glob(pattern)):
            joined = re.sub(r"\n\s*# ?", " ", path.read_text(encoding="utf-8"))
            for name in NAMED_SECTION.findall(joined):
                out.setdefault(name, set()).add(path.relative_to(ROOT).as_posix())
    return out


def test_every_readme_section_named_elsewhere_is_a_heading(text):
    named = named_sections()
    assert {"Run with Docker", "Alert: the primary model is failing", "Metrics"} <= set(named)
    headings = set(re.findall(r"^#{2,6} (.+)$", FENCE.sub("", text), flags=re.M))
    assert {name: files for name, files in named.items() if name not in headings} == {}


def test_the_readme_names_exactly_the_variables_of_env_example(text):
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    variables = set(re.findall(r"^([A-Z][A-Z0-9_]*)=", example, flags=re.M))
    near_env = set(re.findall(r"`([A-Z][A-Z0-9_]+)`[^\n]*?`\.env`", text))
    near_env |= set(re.findall(r"`\.env`[^\n]*?`([A-Z][A-Z0-9_]+)`", text))
    assert variables == {"OPENROUTER_API_KEY", "API_KEYS"}
    assert near_env == variables


def section(markdown: str, heading: str) -> str:
    """The body of a `## heading` section, up to the next `## ` heading."""
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", markdown, flags=re.M | re.S)
    assert match, heading
    return match.group(1)


def test_problem_section_facts_match_the_corpus(text):
    body = section(text, "The problem and the user")
    with (ROOT / "data" / "manifest.csv").open(encoding="utf-8") as f:
        sds = [row for row in csv.DictReader(f) if row["doc_type"] == "sds"]
    pages = [int(row["pages"]) for row in sds]
    languages = {row["language"] for row in sds}
    assert len(pages) == len(sds)
    median = statistics.median(pages)
    assert median == int(median)
    stated = [
        f"{len(sds)} safety data sheets",
        f"median of {int(median)} pages",
        f"from {min(pages)} to {max(pages)} pages",
        f"({sum(pages)} pages in all)",
        f"Those {len(sds)} SDS are in {len(languages)} languages",
    ]
    assert [phrase for phrase in stated if phrase not in body] == []

    quote = "readily accessible during each work shift"
    assert f'"{quote}"' in body
    chunks = (ROOT / "data" / "chunks" / "chunks.jsonl").read_text(encoding="utf-8").splitlines()
    cited = [json.loads(line) for line in chunks if '"D067-s-0032"' in line]
    assert len(cited) == 1 and quote in cited[0]["text"]


def test_problem_section_benefit_numbers_match_the_committed_run(text):
    from tests.test_benefit import committed_summary

    sm = committed_summary()
    h, s = sm["human"], sm["service"]
    body = section(text, "The problem and the user")
    stated = [
        f"On {sm['questions']} questions of this kind",
        f"a median of {h['seconds_p50'] / 60:.1f} minutes per answer by hand",
        f"{h['correct']} of {sm['questions']} answers were right with a source",
        f"The service took a median of {s['e2e_p50_s']:.1f} s",
        f"{s['correct']} of {s['requests']} answers were right with a source",
        f"An answer cost ${s['cost_mean_usd']:.4f} in model calls",
        f"against ${h['cost_mean_usd']:.2f} of a person's time",
    ]
    assert [phrase for phrase in stated if phrase not in body] == []


# S5-03: "Why AI, and not a simpler tool"; since S5-04 the full text is "Why AI: the evidence".
WHY_AI = "Why AI: the evidence"


def optimization_after() -> dict:
    import tomllib

    return tomllib.loads((ROOT / "evals" / "optimization.toml").read_text(encoding="utf-8"))[
        "after"
    ]


def doc_languages() -> dict[str, set[str]]:
    """Each document's languages; `de/fr/it` counts as each of them."""
    with (ROOT / "data" / "manifest.csv").open(encoding="utf-8") as f:
        return {row["id"]: set(row["language"].split("/")) for row in csv.DictReader(f)}


def cross_language(question: dict, languages: dict[str, set[str]]) -> bool:
    """Asked in a language that none of its evidence documents is in."""
    return not any(question["language"] in languages[e["doc_id"]] for e in question["evidence"])


def eval_set(name: str) -> list[dict]:
    import tomllib

    return tomllib.loads((ROOT / "evals" / name).read_text(encoding="utf-8"))["question"]


def test_why_ai_keyword_search_numbers_match_the_retrieval_run(text):
    body = section(text, WHY_AI)
    runs = json.loads((ROOT / "evals" / "results" / "retrieval.json").read_text(encoding="utf-8"))
    rows = {"Keywords only (BM25)": "bm25", "Hybrid + rerank (the assistant)": "hybrid+rerank"}
    for label, setup in rows.items():
        s = runs["runs"]["structure"][setup]["summary"]
        n = s["questions"]
        row = (
            f"| {label} | {s['hits']['5']} of {n} | {n - s['hits']['10']} of {n} | {s['mrr']:.3f} |"
        )
        assert row in body, row
    assert "The test was 15 hand-checked questions" in body


def test_why_ai_r08_example_matches_the_tokenizer_and_the_ranks(text):
    from factory_docs.lexical import tokenize

    body = section(text, WHY_AI)
    (r08,) = [q for q in eval_set("retrieval_gold.toml") if q["id"] == "R08"]
    (evidence,) = r08["evidence"]
    assert f'"{r08["question"]}"' in body
    assert f'"{evidence["quote"].split(":")[0]}"' in body
    chunks = (ROOT / "data" / "chunks" / "chunks.jsonl").read_text(encoding="utf-8").splitlines()
    (chunk,) = [
        c
        for c in map(json.loads, chunks)
        if c["doc_id"] == evidence["doc_id"]
        and c["strategy"] == "structure"
        and evidence["quote"] in c["text"]
    ]
    asked, shared = set(tokenize(r08["question"])), set(tokenize(chunk["text"]))
    assert sorted(asked & shared) == ["зберігати"]
    assert f'only one of the question\'s {len(asked)} words, "зберігати"' in body
    assert not {"stihl", "шампунь"} & shared  # the chunk does not name the product
    ranks = json.loads((ROOT / "evals" / "results" / "retrieval.json").read_text(encoding="utf-8"))
    ranks = {
        s: ranks["runs"]["structure"][s]["questions"]["R08"]["rank"]
        for s in ("bm25", "hybrid+rerank")
    }
    assert ranks["bm25"] is None
    assert f"hybrid + rerank puts it at rank {ranks['hybrid+rerank']}" in body


def test_why_ai_language_and_refusal_numbers_match_the_final_runs(text):
    from tests.test_benefit import committed_summary

    body = section(text, WHY_AI)
    languages = doc_languages()

    # Test set: the final stage 2 run is the one S4-21 compared (evals/optimization.toml).
    run_path = optimization_after()["rag_run"]
    assert f"]({run_path})" in body
    run = json.loads((ROOT / run_path).read_text(encoding="utf-8"))
    score = {q["id"]: q["score"] for q in run["questions"]}
    questions = eval_set("test_set.toml")
    sourced = [q for q in questions if q.get("evidence")]
    cross = [q["id"] for q in sourced if cross_language(q, languages)]
    same = [q["id"] for q in sourced if q["id"] not in cross]
    passed_cross = sum(score[i]["passed"] for i in cross)
    passed_same = sum(score[i]["passed"] for i in same)
    names = ", ".join(cross[:-1]) + f" and {cross[-1]}"
    stated = [
        f"{len(cross)} of the {len(sourced)} test questions with a source",
        f"{names}, German, Ukrainian and French questions to English documents",
        f"passed {passed_cross} of {len(cross)}, against {passed_same} of {len(same)}",
        f"All {len(same) - passed_same} misses in the document's own language were refusals by "
        "the score gate",
    ]
    cross_questions = [q for q in sourced if q["id"] in cross]
    assert {q["language"] for q in cross_questions} == {"de", "uk", "fr"}
    assert {
        lang for q in cross_questions for e in q["evidence"] for lang in languages[e["doc_id"]]
    } == {"en"}
    assert all(score[i]["outcome"] == "below_threshold" for i in same if not score[i]["passed"])

    # Refusals on the same run.
    unanswerable = [q["id"] for q in questions if q["category"] == "unanswerable"]
    refused = [q["id"] for q in sourced if score[q["id"]]["refused"]]
    gate = [i for i in refused if score[i]["outcome"] == "below_threshold"]
    model = [i for i in refused if score[i]["outcome"] == "not_in_documents"]
    assert sorted(gate + model) == refused
    stated += [
        f"refused all {sum(score[i]['refused'] for i in unanswerable)} of {len(unanswerable)} "
        "unanswerable questions",
        f"It also refused {len(refused)} of {len(sourced)} answerable ones",
        f"the score gate refused {', '.join(gate[:-1])} and {gate[-1]} before any model call",
        f"the model refused {', '.join(model)}.",
    ]

    # Benefit run: the service's answers, split the same way.
    sm = committed_summary()
    benefit = eval_set("benefit_set.toml")
    b_cross = {q["id"] for q in benefit if cross_language(q, languages)}
    split = {
        side: [
            s["correct"] for r in sm["rows"] if (r["id"] in b_cross) == side for s in r["service"]
        ]
        for side in (True, False)
    }
    first, last = sorted(b_cross)[0], sorted(b_cross)[-1]
    misses = [r["id"] for r in sm["rows"] for s in r["service"] if not s["correct"]]
    stated += [
        f"{len(b_cross)} of its {len(benefit)} questions ask in another language than their "
        f"document: {first}-{last}",
        f"right with a source in {sum(split[True])} of their {len(split[True])} answers, against "
        f"{sum(split[False])} of {len(split[False])} for the other {len(benefit) - len(b_cross)}",
        # B08's miss is a failed citation check; the other two are the false refusals.
        f"2 of {sm['service']['requests']} answers said that the value was not in the documents",
        "(B02, B04)",
        f"{sm['service']['requests'] - sm['service']['correct']} of {sm['service']['requests']} "
        "answers not right with a source",
    ]
    assert misses == ["B02", "B04", "B08"]
    assert [phrase for phrase in stated if phrase not in body] == []


def test_why_ai_agent_and_registry_numbers_match_their_sources(text):
    from factory_docs.config import load_config
    from factory_docs.metrics import final_output
    from factory_docs.registry import source_run
    from factory_docs.run import RUNS, SUMMARY
    from factory_docs.schema import SafetyDataSheet

    body = section(text, WHY_AI)

    # The agent's off-topic refusal, in the final stage 3 run.
    agent = (ROOT / "evals" / "results" / "agent" / "eval.md").read_text(encoding="utf-8")
    assert f"runs/{Path(optimization_after()['agent_run']).name}/run.json" in agent
    assert "| no_answer | 2 | 1/6 (17%) |" in agent
    assert "| A07 | no_answer | 0/3 |" in agent
    import tomllib

    tasks = tomllib.loads((ROOT / "evals" / "agent_tasks.toml").read_text(encoding="utf-8"))
    (a07,) = [t for t in tasks["task"] if t["id"] == "A07"]
    assert f'"{a07["question"]}" (A07)' in body
    assert "in all 3 runs, and passed 1 of 6 runs of its two `no_answer` tasks" in body

    # The registry: its fields, its source run and its accuracy.
    stage1 = (ROOT / "docs" / "reports" / "stage-1.md").read_text(encoding="utf-8")
    assert "89 of 90 fields (98.9%) on the golden set" in stage1
    assert "got 89 of 90 fields right on the golden set" in body
    run_id = source_run(load_config())
    summary = json.loads((RUNS / run_id / SUMMARY).read_text(encoding="utf-8"))
    fields = SafetyDataSheet.model_fields
    assert (
        f"Stage 1 extracts {len(fields)} fields from each of the {len(summary['docs'])} SDS" in body
    )

    def field(doc_id: str, name: str):
        record = json.loads((RUNS / run_id / f"{doc_id}.json").read_text(encoding="utf-8"))
        return final_output(record)[name]

    # Which question a registry field answers: drafted by Claude, reviewed by the user (S5-03).
    asks = {"T01": "flash_point", "T02": "signal_word", "B01": "un_number", "T12": "flash_point"}
    sets = {q["id"]: q for q in eval_set("test_set.toml") + eval_set("benefit_set.toml")}
    sourced = [q for q in sets.values() if q.get("evidence")]
    stated = [f"have {len(sourced)} questions with a source, and {len(asks)} of them ask"]
    values = {
        qid: [field(e["doc_id"], name) for e in sets[qid]["evidence"]] for qid, name in asks.items()
    }
    # Every evidence document of the question holds the same value, and a key fact matches it.
    assert values["T01"] == [{"min": -17.0, "max": -17.0, "unit": "celsius"}]
    assert "-17 °C" in sets["T01"]["key_facts"][0]
    assert values["T02"] == ["warning", "warning"] and "Warning" in sets["T02"]["key_facts"][0]
    assert values["B01"] == ["UN1066", "UN1066"] and "1066" in sets["B01"]["key_facts"][0]
    # "Flash point: None" in the SDS; the table's null also means "not stated".
    assert values["T12"] == [None] and "None" in sets["T12"]["key_facts"][0]
    stated += [
        "T01, flash point: −17 °C",
        "T02, signal word: warning",
        "B01, UN number: UN1066",
        f"**The other {len(sourced) - len(asks)} ask for things that no column holds:**",
    ]
    assert [phrase for phrase in stated if phrase not in body] == []


# S5-04: the product-level top (decision 46).
TOP = [
    "The problem and the user",
    "Why AI, and not a simpler tool",
    "One question, one answer",
    "Architecture: the layers",
    "Quick start",
    "Example requests",
    "Known limits (all stages)",
]
FIRST_DETAIL = "One request through every layer"  # S5-05
# Prose words a newcomer reads in 10 minutes, at 250 words per minute.
TOP_MAX_WORDS = 2500
BENEFIT_RUN = "evals/results/benefit/20261214T193916Z.json"


def top_part(markdown: str) -> str:
    return markdown.split(f"\n## {FIRST_DETAIL}\n", 1)[0]


def test_the_top_sections_come_first_in_the_order_of_decision_46(text):
    headings = re.findall(r"^## (.+)$", FENCE.sub("", text), flags=re.M)
    after = [FIRST_DETAIL, WHY_AI, "How it was built: four stages"]
    assert headings[: len(TOP) + len(after)] == [*TOP, *after]
    assert headings[len(TOP) + len(after)].startswith("Stage 4")


def prose_words(markdown: str) -> int:
    """Words outside code blocks (the diagram too), table rows and HTML comments."""
    markdown = re.sub(r"<!--.*?-->", "", FENCE.sub("", markdown), flags=re.S)
    lines = [line for line in markdown.splitlines() if not line.lstrip().startswith("|")]
    return len(re.findall(r"\S+", "\n".join(lines)))


def test_the_top_reads_in_ten_minutes(text):
    words = prose_words(top_part(text))
    assert 1500 < words <= TOP_MAX_WORDS, words


def test_why_ai_summary_numbers_match_their_sources(text):
    from tests.test_benefit import committed_summary

    body = section(text, "Why AI, and not a simpler tool")
    assert "](#why-ai-the-evidence)" in body

    retrieval = json.loads((ROOT / "evals" / "results" / "retrieval.json").read_text("utf-8"))
    bm25, best = (retrieval["runs"]["structure"][s]["summary"] for s in ("bm25", "hybrid+rerank"))
    n = bm25["questions"]

    languages = doc_languages()
    run = json.loads((ROOT / optimization_after()["rag_run"]).read_text(encoding="utf-8"))
    score = {q["id"]: q["score"] for q in run["questions"]}
    questions = eval_set("test_set.toml")
    sourced = [q for q in questions if q.get("evidence")]
    cross = [q["id"] for q in sourced if cross_language(q, languages)]
    unanswerable = [q["id"] for q in questions if q["category"] == "unanswerable"]

    sm = committed_summary()
    b_cross = {q["id"] for q in eval_set("benefit_set.toml") if cross_language(q, languages)}
    b_answers = [s["correct"] for r in sm["rows"] if r["id"] in b_cross for s in r["service"]]

    all_sourced = sourced + [q for q in eval_set("benefit_set.toml") if q.get("evidence")]
    stated = [
        f"top 5 for {bm25['hits']['5']} of {n}",
        f"had it for {best['hits']['5']} of {best['questions']}",
        f"On {n} hand-checked questions",
        f"passed {sum(score[i]['passed'] for i in cross)} of {len(cross)} in the test set",
        f"{sum(b_answers)} of {len(b_answers)} such answers were right with a source",
        f"refused all {sum(score[i]['refused'] for i in unanswerable)} of {len(unanswerable)} "
        "unanswerable test questions",
        f"It also refused {sum(score[q['id']]['refused'] for q in sourced)} of {len(sourced)} "
        "answerable ones",
        # The 4 registry questions and their 3 right answers are checked against the stage 1 run
        # in test_why_ai_agent_and_registry_numbers_match_their_sources.
        f"Of {len(all_sourced)} questions with a source, 4 ask for a registry field, and the table "
        "answers 3 of them right",
        f"The other {len(all_sourced) - 4} need free text",
        f"${sm['service']['cost_mean_usd']:.4f} and a median of {sm['service']['e2e_p50_s']:.1f} s",
    ]
    assert [phrase for phrase in stated if phrase not in body] == []


def test_the_example_is_b07_run_2_of_the_committed_benefit_run(text):
    body = section(text, "One question, one answer")
    run = json.loads((ROOT / BENEFIT_RUN).read_text(encoding="utf-8"))
    (request,) = [r for r in run["requests"] if r["query_id"] == "B07" and r["run"] == 2]
    (question,) = [q for q in eval_set("benefit_set.toml") if q["id"] == "B07"]
    answer, client = request["answer"], request["client"]

    assert f"]({BENEFIT_RUN})" in body and "(question B07, run 2)" in body
    assert f'**Question:** "{question["question"]}"' in body
    (shown,) = re.findall(r"^```text\n(.*?)\n```$", body, flags=re.M | re.S)
    assert shown == answer["text"]
    assert answer["citations"] == "ok" and request["status"] == "done"
    stated = [
        f"It took {client['e2e_s']:.1f} s end to end",
        f"The first event came after {client['first_event_s']:.2f} s",
        f"the first text after {client['ttft_s']:.2f} s",
        f"Its model calls cost ${answer['cost_usd']:.4f}",
    ]
    assert [phrase for phrase in stated if phrase not in body] == []

    # Every citation names chunk D003-s-0015, and its quote is in that chunk.
    citations = re.findall(r'\[(D\d{3}-s-\d{4}) "([^"]+)"\]', shown)
    assert f"Code checked all {len(citations)} citations" in body
    chunks = (ROOT / "data" / "chunks" / "chunks.jsonl").read_text(encoding="utf-8").splitlines()
    (chunk,) = [c for c in map(json.loads, chunks) if c["chunk_id"] == "D003-s-0015"]
    assert {cid for cid, _ in citations} == {"D003-s-0015"}
    assert all(quote in chunk["text"] for _, quote in citations)
    assert f'That chunk is "{chunk["section"]}"' in body
    assert f"on page {chunk['page_start']} of [the PDF](data/raw/D003.pdf)" in body
    assert chunk["page_end"] == chunk["page_start"] and chunk["language"] == "pl"
    # The thickness line is in the chunk but not quoted.
    assert '"Grubość rękawic | : 0,5 mm"' in body and "Grubość rękawic | : 0,5 mm" in chunk["text"]
    assert all("Grubość" not in quote for _, quote in citations)

    sm = committed_summary_for_example()
    assert (
        f"one of {sm['service']['requests']} answers in the benefit run, and "
        f"{sm['service']['correct']} of them were right with a source" in body
    )


def committed_summary_for_example() -> dict:
    from tests.test_benefit import RUN, committed_summary

    assert RUN.relative_to(ROOT).as_posix() == BENEFIT_RUN
    return committed_summary()


def test_every_top_limit_links_its_detail(text):
    body = section(text, "Known limits (all stages)")
    items = re.findall(r"^- (.+)$", body, flags=re.M)
    assert len(items) >= 8
    assert [item for item in items if not links(item)] == []


# S5-05: one request through every layer, copied from the committed walkthrough run.
WALK_RUN = "evals/results/walkthrough/20261214T205629Z"
NO_ERROR_SERIES = ("fd_api_errors_total", "fd_provider_attempt_errors_total", "fd_fallbacks_total")


def walk_run() -> tuple[dict, dict[str, dict]]:
    folder = ROOT / WALK_RUN
    run = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    traces = {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in folder.glob("*.json")
        if path.name != "run.json"
    }
    return run, traces


def blocks_of(markdown: str) -> list[str]:
    """The bodies of the code blocks, without their fences."""
    return [block.split("\n", 1)[1].rsplit("\n", 1)[0] for block in FENCE.findall(markdown)]


def until_end_to_end(lines: list[str]) -> list[str]:
    end = next(i for i, line in enumerate(lines) if line.startswith("end-to-end"))
    return lines[: end + 1]


def test_the_walkthrough_run_is_complete_and_holds_no_raw_email():
    from evals.walkthrough import pii_leaks

    run, traces = walk_run()
    assert run["complete"] is True
    ids = [run["main"]["trace_id"], run["hit"]["trace_id"], *run["job"]["trace_ids"]]
    ids.append(run["fallback"]["trace_id"])
    assert sorted(ids) == sorted(traces) and run["trace_files"] == sorted(f"{t}.json" for t in ids)
    replies = [run["main"]["done"], run["hit"]["done"], run["fallback"]["body"]]
    assert pii_leaks([traces, replies], "shift@example.com") == []
    assert "shift@example.com" in run["main"]["question"]  # it was sent, and masked
    assert "[EMAIL_1]" in traces[run["main"]["trace_id"]]["question"]
    # the run's cost is the guard difference, and the four parts add up to it
    parts = [run["main"]["done"]["cost_usd"], run["hit"]["done"]["cost_usd"]]
    parts += [run["job"]["cost_usd"], run["fallback"]["body"]["cost_usd"]]
    assert sum(parts) == pytest.approx(run["cost_usd"], abs=1e-6)


def test_the_walkthrough_section_copies_its_committed_run(text):
    from evals.walkthrough import layer_steps, moved_lines, steps_table
    from factory_docs.tracing import waterfall

    body = section(text, FIRST_DETAIL)
    blocks = blocks_of(body)
    run, traces = walk_run()
    main, hit, job, fb = run["main"], run["hit"], run["job"], run["fallback"]
    main_t, hit_t, fb_t = (traces[r["trace_id"]] for r in (main, hit, fb))
    done = main["done"]
    assert f"[{WALK_RUN}/]({WALK_RUN}/)" in body
    assert f"The whole run cost ${run['cost_usd']:.4f}" in body
    assert main["question"] in blocks

    # the request: a miss, one email masked, the citations of one chunk
    assert (main["x_cache"], done["guardrails"]["pii_masked"]) == ("miss", {"email": 1})
    assert '`"pii_masked": {"email": 1}`' in body
    chunk = "D003-s-0015"
    assert f"with {done['answer'].count('[' + chunk)} citations of chunk `{chunk}`" in body
    assert "[EMAIL_1]" in done["answer"] and "Butyl" not in done["answer"]  # answered in uk

    # the step table and the waterfall, from the saved trace
    assert "\n".join(steps_table(layer_steps(main_t))) in body
    assert "\n".join(until_end_to_end(waterfall(main_t))) in blocks
    tools = [s for s in main_t["spans"] if s["name"] == "tool"]
    rerank = next(s for s in main_t["spans"] if s["name"] == "search.rerank")
    assert (
        f"The search took {tools[0]['duration_s']:.2f} s, {rerank['duration_s']:.2f} s of it in "
        f"the reranker, and the registry lookup took {tools[1]['duration_s'] * 1000:.1f} ms"
    ) in body

    # the stream
    e, c = main["events"], main["client"]
    assert (
        f"{e['step']} `step`, {e['tool']} `tool`, {e['token']} `token` and {e['done']} `done`"
    ) in body
    assert f"The first event came after {c['first_event_s']:.2f} s" in body
    assert f"The first text came after {c['first_token_s']:.2f} s" in body
    assert f"`done` came after {c['e2e_s']:.2f} s" in body
    assert (
        f"citations `{done['citations']}`, {done['model_calls']} model calls, "
        f"{done['tokens']} tokens and ${done['cost_usd']:.4f}"
    ) in body

    # the metrics block: every line is one the request moved, and no error counter moved
    metrics = next(b for b in blocks if b.startswith("# traffic"))
    shown = [line for line in metrics.splitlines() if not line.startswith("#")]
    assert len(shown) >= 15
    assert set(shown) <= set(moved_lines(main["metrics_moved"]))
    assert not [r for r in main["metrics_moved"] if r["name"] in NO_ERROR_SERIES]

    # the same request again
    assert (hit["x_cache"], hit["events"], hit["done"]["model_calls"]) == ("hit", {"done": 1}, 0)
    assert hit["done"]["cost_usd"] == 0
    assert f"after {hit['client']['e2e_s'] * 1000:.1f} ms on the client" in body
    assert f"Its trace (`{hit['trace_id']}`)" in body
    assert hit_t["cache"]["source_trace_id"] == main["trace_id"]
    assert f"`cache.lookup` found the answer of trace `{main['trace_id']}`" in body
    rate = next(r for r in hit["metrics_moved"] if r["name"] == "fd_key_rate_window_requests")
    assert f"`fd_key_rate_window_requests` {rate['before']:.0f} -> {rate['after']:.0f}" in body
    assert not [r for r in hit["metrics_moved"] if "spent" in r["name"]]

    # the job
    assert all(check["passed"] for check in job["checks"])
    assert "\n".join(job["lines"]) in blocks
    assert f"for ${job['cost_usd']:.4f} in all" in body
    e2e = [traces[t]["timing"]["e2e_s"] for t in job["trace_ids"]]
    assert f"({min(e2e):.1f}-{max(e2e):.1f} s each)" in body
    spent = next(r for r in job["metrics_moved"] if r["name"] == "fd_key_spent_today_usd")
    assert f"`fd_key_spent_today_usd` {spent['before']:g} -> {spent['after']:g}" in body

    # the fallback
    reply = fb["body"]
    assert (fb["http_status"], reply["fallback"], fb["x_cache"]) == (200, True, "miss")
    assert fb["container"]["model_faults"] == "503" and "-e MODEL_FAULTS=503" in body
    assert f"The reply was 200 after {fb['client']['e2e_s']:.2f} s" in body
    assert f'and ${reply["cost_usd"]:.4f}: "{reply["answer"]}"' in body
    excerpt = next(b for b in blocks if b.startswith(f"trace {fb['trace_id']}"))
    assert set(excerpt.splitlines()) <= set(until_end_to_end(waterfall(fb_t)))
    (error,) = fb_t["fallback"]["errors"]
    assert error["status"] == 503 and f"failed {error['attempts']} times" in body
    attempts: dict[str, dict] = {}  # the first attempt of each role, in call 1
    for s in fb_t["spans"]:
        if s["name"] == "model.attempt":
            attempts.setdefault(s["attrs"]["role"], s)
    assert f"`model.attempt` span of {attempts['primary']['duration_s']:.2f} s" in body
    assert f"took {attempts['fallback']['duration_s']:.2f} s" in body
    fb_moved = moved_lines(fb["metrics_moved"])
    fallback_part = body.split("### The fallback")[1]
    for line in re.findall(r"`(fd_[^`]+)`", fallback_part):
        assert line in fb_moved, line
