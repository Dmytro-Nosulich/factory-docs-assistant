"""REFLECTION.md (S3-17): every link it gives resolves.

Relative links must name a file in the repo. Commit and blob links must point to this repository
with a full hash; when the checkout has history (not CI's shallow clone), the commit, and for a
blob link the file at that commit, must exist.
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REFLECTION = ROOT / "REFLECTION.md"
REPO_URL = "https://github.com/Dmytro-Nosulich/factory-docs-assistant"


@pytest.fixture(scope="module")
def text() -> str:
    return REFLECTION.read_text(encoding="utf-8")


def links(text: str) -> list[str]:
    return re.findall(r"\]\(([^)\s]+)\)", text)


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def has_history() -> bool:
    out = git("rev-parse", "--is-shallow-repository")
    return out.returncode == 0 and out.stdout.strip() == "false"


def test_three_to_five_episodes(text):
    episodes = re.findall(r"^## Episode \d+:", text, flags=re.M)
    assert 3 <= len(episodes) <= 5


def test_links_the_coding_agent_instructions(text):
    assert ".claude/CLAUDE.md" in links(text)


def test_every_relative_link_exists(text):
    relative = [t.split("#")[0] for t in links(text) if not t.startswith("http")]
    assert len(relative) > 15
    missing = [t for t in relative if not (ROOT / t).exists()]
    assert missing == []


def test_every_web_link_is_this_repo_with_a_full_hash(text):
    web = [t for t in links(text) if t.startswith("http")]
    assert len(web) > 10
    pattern = re.escape(REPO_URL) + r"/(commit/[0-9a-f]{40}|blob/[0-9a-f]{40}/\S+)"
    bad = [t for t in web if not re.fullmatch(pattern, t)]
    assert bad == []


@pytest.mark.skipif(not has_history(), reason="shallow checkout: commit history not available")
def test_every_linked_commit_and_blob_exists(text):
    missing = []
    for t in links(text):
        if m := re.fullmatch(re.escape(REPO_URL) + r"/commit/([0-9a-f]{40})", t):
            target = f"{m.group(1)}^{{commit}}"
        elif m := re.fullmatch(re.escape(REPO_URL) + r"/blob/([0-9a-f]{40})/(\S+)", t):
            target = f"{m.group(1)}:{m.group(2)}"
        else:
            continue
        if git("cat-file", "-e", target).returncode != 0:
            missing.append(t)
    assert missing == []
