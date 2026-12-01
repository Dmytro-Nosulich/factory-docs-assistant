"""README.md (S3-18): every link, anchor, repo path and make target it names exists.

- A relative link names a file in the repo; an `#anchor` (in the README or in a linked Markdown
  file) names one of that file's headings, slugged as GitHub does.
- A backticked repo path (it has a `/` and starts with a top-level entry of the repo, or with
  `factory_docs/`) exists, or git ignores it (run output such as `results/agent/traces/`).
  Placeholders (`<run_id>`) are skipped; a `*` is a glob that must match something.
- Every `make <target>` in inline code or in a code block is a Makefile target.
"""

import re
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
