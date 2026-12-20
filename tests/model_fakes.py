"""Builders for controlled model responses (OpenAI chat.completion JSON over the fake HTTP transport)."""

from __future__ import annotations

import json
from typing import Any

import httpx


def _response(message: dict[str, Any], finish: str, usage: tuple[int, int, int | None] = (15, 5, None)) -> httpx.Response:
    """``usage`` is (prompt tokens, completion tokens, reasoning tokens or None when the provider does not report them)."""
    prompt, completion, reasoning = usage
    body: dict[str, Any] = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
    if reasoning is not None:
        body["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return httpx.Response(200, json={
        "id": "fake", "object": "chat.completion", "created": 0, "model": "fake/model",
        "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": finish}],
        "usage": body})


def say(text: str, *, finish: str = "stop", usage: tuple[int, int, int | None] = (15, 5, None)) -> httpx.Response:
    return _response({"content": text}, finish, usage)


def say_json(payload: dict[str, Any]) -> httpx.Response:
    return say(json.dumps(payload))


def call_tools(*calls: tuple[str, dict[str, Any] | str]) -> httpx.Response:
    """One assistant reply that selects tools; an argument ``str`` is sent verbatim (to model bad JSON)."""
    tool_calls = [{"id": f"call_{i}", "type": "function",
                   "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}
                  for i, (name, args) in enumerate(calls, 1)]
    return _response({"content": None, "tool_calls": tool_calls}, "tool_calls")
