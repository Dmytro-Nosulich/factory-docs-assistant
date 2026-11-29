"""Test helpers for the SDS registry (S3-07) and the agent's MCP client (S3-08): a tiny fake
stage 1 run and a registry file built from it. D903 is the restricted (`ehs`) record; D903 and
D904 share CAS 67-63-0, so find_by_cas has a mixed allowed + withheld case. Shared by
test_registry.py and test_mcp_client.py."""

import json
from pathlib import Path

from factory_docs.config import Config, load_config
from factory_docs.registry import build_registry

CONFIG = load_config()
RUN_ID = "20990101T000000Z_haiku-5.5_v2"
RESTRICTED = "D903"


def component(name, cas, low=None, high=None):
    concentration = (
        None if low is None and high is None else {"min": low, "max": high, "unit": "percent"}
    )
    return {"name": name, "cas_number": cas, "concentration": concentration}


def sds(name, language="en", signal="warning", components=(), hazards=(), flash=None, un=None):
    return {
        "product_name": name,
        "language": language,
        "signal_word": signal,
        "physical_state": "liquid",
        "components": list(components),
        "hazard_statements": [{"code": c, "text": t} for c, t in hazards],
        "flash_point": flash,
        "un_number": un,
        "revision_date": "2024-01-31",
    }


OUTPUTS = {
    "D901": sds(
        "Stickstoff, verdichtet",
        "de",
        components=[component("Stickstoff", "7727-37-9", 99.5)],
        hazards=[("H280", "Enthält Gas unter Druck")],
        un="UN1066",
    ),
    "D902": sds("Nitrogen, compressed", components=[component("Nitrogen", "7727-37-9", 99.5)]),
    "D903": sds(
        "Sulfuric acid 96 %",
        signal="danger",
        components=[
            component("sulfuric acid", "7664-93-9", 93, 99.5),
            component("2-propanol", "67-63-0", 1),
        ],
        hazards=[("H314", "Causes severe skin burns and eye damage")],
        un="UN1830",
    ),
    "D904": sds(
        "Visor cleaner",
        components=[component("propan-2-ol", "67-63-0", None, 5)],
        flash={"min": 65.0, "max": None, "unit": "celsius"},
    ),
    "D905": None,  # an invalid extraction: skipped
    "D906": sds("Antifreeze"),
    "D907": sds("Antifreeze Coolant Plus"),
}


def write_run(runs_dir: Path) -> Path:
    run_dir = runs_dir / RUN_ID
    run_dir.mkdir(parents=True)
    summary = {
        "run_id": RUN_ID,
        "model": {"key": "haiku-5.5"},
        "prompt": {"name": "extract", "version": "v2", "sha256": "abc123def456"},
        "docs": list(OUTPUTS),
    }
    (run_dir / "run.json").write_text(json.dumps(summary), encoding="utf-8")
    for doc_id, output in OUTPUTS.items():
        record = {
            "doc_id": doc_id,
            "status": "valid" if output else "invalid",
            "final_status": "valid" if output else "invalid",
            "output": output,
            "repair": None,
        }
        (run_dir / f"{doc_id}.json").write_text(json.dumps(record), encoding="utf-8")
    return runs_dir


def config_with(**registry) -> Config:
    settings = CONFIG.registry.model_copy(update={"restricted": {"ehs": [RESTRICTED]}, **registry})
    return CONFIG.model_copy(update={"registry": settings})


TEST_CONFIG = config_with()


def build_test_registry(tmp_path: Path) -> Path:
    """The registry file of the fake run, in tmp_path."""
    path = tmp_path / "registry" / "sds.sqlite"
    build_registry(TEST_CONFIG, write_run(tmp_path / "runs"), path, RUN_ID)
    return path
