"""Copy the local index into a Qdrant server for the service and the worker (S4-11, decision 34).

`make index` builds data/index/qdrant/ in local mode, which one process at a time can open. The
API and the worker both search, so compose runs a Qdrant server, and this script copies both
collections into it (dense and BM25 vectors, payloads). Each copy is named after the build
(`structure-<build id>`, the hash of data/index/index_build.json that the answer cache uses), and
`structure` becomes an alias of it in one step, so a running API never sees a half-filled
collection. A collection whose alias already names the current build is skipped, so running it on
every `docker compose up` costs a few calls.

It ends with one search through the server, as the service searches; that also downloads the
reranker into the model cache before the API and the worker start. Free: no model calls.
Usage: uv run python scripts/load_index.py [--url http://localhost:6333] [--wait-s 60] [--no-smoke]
  --url  the server (default: QDRANT_URL, else [index] url)
"""

import argparse
import json
import sys
import time

from qdrant_client import QdrantClient

from factory_docs.config import ROOT, load_config
from factory_docs.index import build_inputs, load_collection, stale_reasons
from factory_docs.retriever import IndexNotReady, index_url, open_client, open_retriever
from factory_docs.service.cache import index_build_id

RECORD = ROOT / "data" / "index" / "index_build.json"
SMOKE_QUERY = "flash point"


def wait_for(client: QdrantClient, url: str, wait_s: float) -> None:
    """Until the server answers (compose starts it next to this script), at most wait_s."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            client.get_collections()
            return
        except Exception as error:  # connection refused, server still starting
            if time.monotonic() >= deadline:
                sys.exit(f"Qdrant at {url} did not answer within {wait_s:.0f} s: {error}")
            time.sleep(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", help="the Qdrant server (default: QDRANT_URL, else [index] url)")
    parser.add_argument("--wait-s", type=float, default=60, help="how long to wait for the server")
    parser.add_argument("--no-smoke", action="store_true", help="skip the search at the end")
    args = parser.parse_args()
    config = load_config()
    url = args.url or index_url(config)
    if not url:
        sys.exit("No Qdrant server: set QDRANT_URL or [index] url, or pass --url")
    if not RECORD.exists():
        sys.exit(f"No build record {RECORD.relative_to(ROOT)}; run `make index` first")
    record = json.loads(RECORD.read_text(encoding="utf-8"))
    build_id = index_build_id(config)
    try:
        source = open_client(config)
    except IndexNotReady as e:
        sys.exit(str(e))
    target = QdrantClient(url=url)
    try:
        points = {
            c.name: source.count(c.name, exact=True).count
            for c in source.get_collections().collections
        }
        reasons = stale_reasons(record, build_inputs(config), points)
        if reasons:
            sys.exit("The local index is stale; run `make index` first: " + "; ".join(reasons))
        wait_for(target, url, args.wait_s)
        for name in config.index.collections:
            start = time.perf_counter()
            status = load_collection(
                source, target, name, build_id, record["collections"][name]["points"]
            )
            seconds = time.perf_counter() - start
            print(f"{name}: {status} ({name}-{build_id}, {points[name]} points, {seconds:.1f} s)")
    finally:
        source.close()
        target.close()
    print(f"Index build {build_id} is in Qdrant at {url}")
    if args.no_smoke:
        return
    start = time.perf_counter()
    with open_retriever(config, url=url) as retriever:
        hits = retriever.search(SMOKE_QUERY)
    if not hits:
        sys.exit(f"Smoke search {SMOKE_QUERY!r} through {url} found nothing")
    top = hits[0]
    print(
        f"Smoke search {SMOKE_QUERY!r}: {len(hits)} hits, top {top.chunk.chunk_id} "
        f"(score {top.score:.2f}), {time.perf_counter() - start:.1f} s with model loading"
    )


if __name__ == "__main__":
    main()
