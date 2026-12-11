#!/bin/sh
# The compose `init` one-shot (S4-11): everything the API and the worker need before they start.
# Free: no model calls, no keys. Each step skips work that is already done, so it runs on every
# `docker compose up`.
#  1. the index from the committed chunks, only when stale (first start: embeds every chunk);
#  2. the SDS registry for our MCP server (a few seconds);
#  3. the index copied into the Qdrant server, then one search, which also downloads the reranker.
set -eu
python scripts/build_index.py --if-stale
python scripts/build_registry.py
python scripts/load_index.py
