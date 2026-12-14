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
