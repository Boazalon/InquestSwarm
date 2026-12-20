"""Offline test harness: fake OpenAI-compatible provider and a network guard.

No test may reach the network or read real API keys. Any socket connection attempt
is recorded and fails the test, so a framework-internal model call that bypasses
the gateway is detected instead of silently going out.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
from collections.abc import Callable
from typing import Any

import httpx
import pytest

# Must be set before crewai is imported anywhere.
os.environ["CREWAI_DISABLE_TELEMETRY"] = "true"
os.environ["CREWAI_TRACING_ENABLED"] = "false"
os.environ["CREWAI_DISABLE_VERSION_CHECK"] = "true"  # otherwise CrewAI contacts pypi.org
os.environ["OTEL_SDK_DISABLED"] = "true"

FAKE_KEY = "fake-key-for-offline-tests"


def completion(text: str, *, total_tokens: int = 15) -> httpx.Response:
    """A minimal OpenAI chat.completion response."""
    return httpx.Response(
        200,
        json={
            "id": "fake-1",
            "object": "chat.completion",
            "created": 0,
            "model": "fake/model",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": total_tokens - 5, "completion_tokens": 5, "total_tokens": total_tokens},
        },
    )


def error(status: int) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": f"fake error {status}", "code": status}})


Responder = Callable[[dict[str, Any], int], "httpx.Response | Exception"]


class FakeProvider:
    """Counts every HTTP request that actually leaves the OpenAI client."""

    def __init__(self, responder: Responder) -> None:
        self._responder = responder
        self._lock = threading.Lock()
        self.bodies: list[dict[str, Any]] = []

    @property
    def count(self) -> int:
        with self._lock:
            return len(self.bodies)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        with self._lock:
            self.bodies.append(body)
            n = len(self.bodies)
        result = self._responder(body, n)
        if isinstance(result, Exception):
            raise result
        return result

    def sync_client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self._handle))

    def async_client(self) -> httpx.AsyncClient:
        # Run the (possibly sleeping) responder off the event loop, like real network I/O.
        async def handle(request: httpx.Request) -> httpx.Response:
            return await asyncio.to_thread(self._handle, request)

        return httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.fixture
def fake_provider() -> Callable[[Responder], FakeProvider]:
    return FakeProvider


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch):
    """Block and record every outbound socket connection; hide real keys."""
    for var in ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "LANGFUSE_SECRET_KEY", "DD_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    attempts: list[Any] = []

    def blocked(self: socket.socket, address: Any, *args: Any) -> Any:
        attempts.append(address)
        raise ConnectionRefusedError(f"network blocked in offline tests: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    yield attempts
    assert attempts == [], f"unexpected network connection attempts: {attempts}"
