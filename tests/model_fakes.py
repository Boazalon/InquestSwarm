"""Builders for controlled model responses (OpenAI chat.completion JSON over the fake HTTP transport)."""

from __future__ import annotations

import json
from typing import Any

import httpx


def _response(message: dict[str, Any], finish: str, total_tokens: int = 20) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "fake", "object": "chat.completion", "created": 0, "model": "fake/model",
        "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": finish}],
        "usage": {"prompt_tokens": total_tokens - 5, "completion_tokens": 5, "total_tokens": total_tokens}})


def say(text: str) -> httpx.Response:
    return _response({"content": text}, "stop")


def say_json(payload: dict[str, Any]) -> httpx.Response:
    return say(json.dumps(payload))


def call_tools(*calls: tuple[str, dict[str, Any] | str]) -> httpx.Response:
    """One assistant reply that selects tools; an argument ``str`` is sent verbatim (to model bad JSON)."""
    tool_calls = [{"id": f"call_{i}", "type": "function",
                   "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}
                  for i, (name, args) in enumerate(calls, 1)]
    return _response({"content": None, "tool_calls": tool_calls}, "tool_calls")
