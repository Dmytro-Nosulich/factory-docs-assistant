"""Print the spans of a saved service trace as a waterfall (S4-16).

Usage: uv run python scripts/trace_spans.py TRACE   (make trace-spans TRACE=...)
TRACE is a trace ID (a file in `[api] traces_dir`, as the X-Trace-Id header and the reply's
trace_id name it) or a path to a trace file. Each line is one span: its start and duration in
seconds from the start of the request, its name indented under the span it ran in, and its main
attributes. The last lines give the end-to-end time, the time the top-level spans cover and the
rest, then the total per stage. Free: no model calls.
"""

import argparse
import json
import sys
from pathlib import Path

from factory_docs.config import ROOT, load_config
from factory_docs.tracing import waterfall


def trace_path(value: str) -> Path:
    path = Path(value)
    if path.suffix == ".json" or path.exists():
        return path
    return ROOT / load_config().api.traces_dir / f"{value}.json"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trace", help="a trace ID or a trace file")
    args = parser.parse_args()
    path = trace_path(args.trace)
    try:
        trace = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"trace-spans: cannot read {path}: {e}", file=sys.stderr)
        return 1
    if not trace.get("spans"):
        print(f"trace-spans: {path.name} has no spans (a CLI or eval trace, or saved before S4-16)")
        return 1
    print("\n".join(waterfall(trace)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
