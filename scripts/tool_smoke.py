"""Live smoke test of tool calling: Haiku 5.5 asks for one tool, then answers (S3-02).

Usage: uv run python scripts/tool_smoke.py [--model haiku-5.5] [--stream]
Two paid calls (well under $0.001). Call 1 sends a question and one toy tool,
`lookup_flash_point`; the model must ask for it exactly once, with JSON arguments. Call 2
sends back a canned tool result in the OpenAI message format the agent loop (S3-04) will use,
and the model must answer in text. The toy tool is not part of the agent: the real tools come
in S3-03. Writes results/agent/smoke/tool_call.json (gitignored; stage 3 budget, decision 29).

--stream (S4-03) runs the same two calls on the async client with a streamed reply: the
answer is printed piece by piece as it arrives, with the time to the first token, and the
usage and cost must come in the final chunk. Writes results/service/smoke/stream_call.json
(gitignored; stage 4 spending, decision 42).
"""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

from factory_docs.clients import make_async_client, make_client
from factory_docs.config import load_config, load_env
from factory_docs.openrouter import OpenRouterClient

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "results" / "agent" / "smoke" / "tool_call.json"
STREAM_OUT = ROOT / "results" / "service" / "smoke" / "stream_call.json"
TOOL = {
    "type": "function",
    "function": {
        "name": "lookup_flash_point",
        "description": "Return the flash point of a product from its safety data sheet.",
        "parameters": {
            "type": "object",
            "properties": {"product_name": {"type": "string", "description": "trade name"}},
            "required": ["product_name"],
            "additionalProperties": False,
        },
    },
}
MESSAGES = [
    {"role": "system", "content": "Answer from tool results only. Use the tools you are given."},
    {"role": "user", "content": "What is the flash point of the product TEST-SOLVENT-1?"},
]
# A made-up product, so the canned value is never mistaken for data from a real SDS
CANNED_RESULT = json.dumps(
    {"product_name": "TEST-SOLVENT-1", "flash_point": {"min": 62, "max": None, "unit": "celsius"}}
)


def show(label: str, turn) -> None:
    r = turn.response
    print(
        f"{label}: finish {r.finish_reason}, provider {r.provider}, attempts {r.attempts}, "
        f"tokens {r.prompt_tokens}/{r.completion_tokens}, cost ${r.cost_usd}, {r.latency_s} s"
        + (f", first token after {r.ttft_s} s" if r.ttft_s is not None else "")
    )
    for call in turn.tool_calls:
        print(f"  tool call {call.id}: {call.name}({call.arguments})")
    if r.content:
        print(f"  text: {r.content}")


def first_problems(first) -> list[str]:
    if len(first.tool_calls) != 1 or first.tool_calls[0].name != "lookup_flash_point":
        return [f"expected one lookup_flash_point call, got {first.tool_calls}"]
    try:
        json.loads(first.tool_calls[0].arguments)
    except json.JSONDecodeError as e:
        return [f"tool arguments are not JSON: {e}"]
    return []


def tool_result(first) -> dict:
    return {"role": "tool", "tool_call_id": first.tool_calls[0].id, "content": CANNED_RESULT}


def stream_problems(turn, tokens: list[str]) -> list[str]:
    r = turn.response
    problems = []
    if r.ttft_s is None:
        problems.append("no time to the first token")
    if r.cost_usd is None or r.prompt_tokens is None:
        problems.append("no usage or cost in the final chunk")
    if "".join(tokens) != (r.content or ""):
        problems.append("the streamed pieces do not add up to the content")
    return problems


async def stream_smoke(model_key: str) -> tuple[dict, list[str], float]:
    """The two calls, streamed (S4-03); call 2's text is printed as it arrives."""
    async with make_async_client(model_key, load_config()) as client:
        tokens: list[str] = []

        async def on_token(text: str) -> None:
            tokens.append(text)
            sys.stdout.write(text)
            sys.stdout.flush()

        first = await client.chat_with_tools(MESSAGES, [TOOL], stream=True, on_token=on_token)
        show("call 1 (streamed)", first)
        problems = first_problems(first) + stream_problems(first, tokens)
        second, second_tokens = None, []
        if not problems:
            tokens.clear()
            print("call 2 streaming: ", end="")
            second = await client.chat_with_tools(
                [*MESSAGES, first.message, tool_result(first)],
                [TOOL],
                stream=True,
                on_token=on_token,
            )
            print()
            second_tokens = list(tokens)
            show("call 2 (streamed)", second)
            if second.tool_calls or not second.response.content:
                problems.append("expected a text answer after the tool result")
            problems += stream_problems(second, second_tokens)
            if len(second_tokens) < 2:
                problems.append(f"the answer came in {len(second_tokens)} piece(s), not a stream")
        turns = [t for t in (first, second) if t is not None]
        record = {
            "model_key": model_key,
            "slug": client.model.slug,
            "stream": True,
            "calls": [asdict(t) for t in turns],
            "call_2_pieces": len(second_tokens),
            "problems": problems,
        }
        return record, problems, sum(t.response.cost_usd or 0.0 for t in turns)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="haiku-5.5", help="OpenRouter model key")
    parser.add_argument("--stream", action="store_true", help="async client, streamed (S4-03)")
    args = parser.parse_args()

    load_env()
    if args.stream:
        record, problems, cost = asyncio.run(stream_smoke(args.model))
        save(STREAM_OUT, record, cost, problems)
        print("stream smoke test OK: one streamed tool call, then a streamed text answer")
        return
    client = make_client(args.model, load_config())
    if not isinstance(client, OpenRouterClient):
        parser.error(f"{args.model!r} is not an OpenRouter model")
    try:
        first = client.chat_with_tools(MESSAGES, [TOOL])
        show("call 1", first)
        problems = first_problems(first)
        second = None
        if not problems:
            second = client.chat_with_tools([*MESSAGES, first.message, tool_result(first)], [TOOL])
            show("call 2", second)
            if second.tool_calls or not second.response.content:
                problems.append("expected a text answer after the tool result")
    finally:
        client.close()

    record = {
        "model_key": args.model,
        "slug": client.model.slug,
        "calls": [asdict(t) for t in (first, second) if t is not None],
        "problems": problems,
    }
    cost = sum(t.response.cost_usd or 0.0 for t in (first, second) if t is not None)
    save(OUT, record, cost, problems)
    print("smoke test OK: one tool call, then a text answer")


def save(path: Path, record: dict, cost: float, problems: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"total cost ${cost:.6f}; saved {path.relative_to(ROOT)}")
    if problems:
        raise SystemExit("smoke test failed: " + "; ".join(problems))


if __name__ == "__main__":
    main()
