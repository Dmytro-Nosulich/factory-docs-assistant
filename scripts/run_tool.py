"""Run one agent tool through the registry on the real index, with no model call (S3-03).

Usage: uv run python scripts/run_tool.py --name search_corpus --args '{"query": "..."}' [--pretty]
       uv run python scripts/run_tool.py --specs
Prints the status, the duration and the text the model would get back, so a tool, its argument
checks and its error texts can be tried by hand. --specs prints the tool definitions that
`chat_with_tools` sends. Free: the index and models are local.
"""

import argparse
import json

from factory_docs.config import load_config
from factory_docs.corpus_tools import corpus_registry
from factory_docs.models import ToolCall
from factory_docs.retriever import open_retriever


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--specs", action="store_true", help="print the tool definitions")
    parser.add_argument("--name", help="tool name, e.g. search_corpus")
    parser.add_argument("--args", default="{}", help="the arguments as the model writes them")
    parser.add_argument("--pretty", action="store_true", help="indent the JSON reply")
    args = parser.parse_args()
    if not args.specs and not args.name:
        parser.error("give --name and --args, or --specs")

    config = load_config()
    with open_retriever(config) as retriever, corpus_registry(config, retriever) as registry:
        if args.specs:
            print(json.dumps(registry.specs(), indent=2, ensure_ascii=False))
            print(f"description versions: {registry.versions()}")
            return
        result = registry.run(ToolCall(id="manual-1", name=args.name, arguments=args.args))
    print(f"status {result.status}, {result.duration_s} s, {len(result.content)} characters")
    content = result.content
    if args.pretty:
        content = json.dumps(json.loads(content), indent=2, ensure_ascii=False)
    print(content)


if __name__ == "__main__":
    main()
