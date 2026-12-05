"""Measure SSE arrival at an integrated chat endpoint for a synthetic read-only question."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time

import httpx

from eval.run import distribution

VISIBLE = {"status", "message", "card", "handoff", "error"}


async def measure_turn(client: httpx.AsyncClient, url: str, payload: dict, token: str) -> dict:
    started = time.monotonic()
    first = None
    outcome = None
    event_types = []
    data_lines = []
    async with client.stream(
        "POST", url, json=payload, headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}
    ) as response:
        response.raise_for_status()
        if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
            raise ValueError("chat response is not an SSE stream")
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
            elif not line and data_lines:
                event = json.loads("\n".join(data_lines))
                data_lines.clear()
                if not isinstance(event, dict):
                    raise ValueError("unexpected SSE event shape")
                kind = event.get("type")
                if kind in VISIBLE:
                    event_types.append(kind)
                    if first is None:
                        first = (time.monotonic() - started) * 1000
                    if kind in {"message", "card", "handoff", "error"}:
                        outcome = kind
    if outcome is None:
        raise ValueError("SSE stream ended without a final visible event")
    return {
        "first_event_ms": first,
        "turn_elapsed_ms": (time.monotonic() - started) * 1000,
        "outcome": outcome,
        "event_types": event_types,
    }


async def run(args: argparse.Namespace, token: str) -> dict:
    payload = {"message": args.message, "history": []}
    if args.conversation_id:
        payload = {"message": args.message, "conversation_id": args.conversation_id}
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0), trust_env=False) as client:
        samples = []
        for _ in range(args.repeats):
            async with asyncio.timeout(30):
                samples.append(await measure_turn(client, args.url, payload, token))
    return {
        "source": args.source,
        "environment": args.environment,
        "first_event_ms": distribution([sample["first_event_ms"] for sample in samples]),
        "turn_elapsed_ms": distribution([sample["turn_elapsed_ms"] for sample in samples]),
        "errors": sum(sample["outcome"] == "error" for sample in samples),
        "samples": samples,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--source", choices=["fake", "live-stand"], required=True)
    parser.add_argument("--message", default="Какой у меня тариф?")
    parser.add_argument("--conversation-id")
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.repeats <= 100:
        parser.error("--repeats must be between 1 and 100")
    token = os.environ.get("EVAL_ACCESS_TOKEN", "").strip()
    if not token:
        parser.error("set EVAL_ACCESS_TOKEN for a test subscriber")
    try:
        report = asyncio.run(run(args, token))
    except httpx.HTTPStatusError as exc:
        parser.exit(2, f"Chat HTTP {exc.response.status_code}\n")
    except (httpx.RequestError, TimeoutError, ValueError) as exc:
        parser.exit(2, f"Chat probe failed ({type(exc).__name__})\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
