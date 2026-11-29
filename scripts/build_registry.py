"""Build the SDS registry for the MCP server (S3-07): a read-only SQLite file from the stage 1
production choice (`[registry]` model and prompt version, newest complete run).

Usage: uv run python scripts/build_registry.py
Prints the build report: records per access group, components without a CAS number, and stored
CAS numbers that fail the check digit (kept as extracted). Free: no model calls.
"""

from factory_docs.config import load_config
from factory_docs.registry import build_registry


def main() -> None:
    report = build_registry(load_config())
    print("\n".join(report.lines()))


if __name__ == "__main__":
    main()
