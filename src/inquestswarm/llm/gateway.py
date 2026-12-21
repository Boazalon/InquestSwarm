"""Single exit point for every model request.

Design rules:
- The OpenAI SDK's built-in retries are disabled (``max_retries=0``). The gateway
  performs retries itself, so every attempt reserves one unit of the shared
  ``CallBudget`` before it is sent.
- Retries are bounded (``max_attempts``) and only for transient failures
  (connection errors, timeouts, HTTP 429, HTTP 5xx).
- The final failure is raised as ``ModelCallFailed`` with no chained provider
  exception and a neutral message. Frameworks that retry "rate-limit-looking"
  errors on their own (CrewAI does) therefore cannot multiply our attempts.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx
import openai
from openai import AsyncOpenAI, OpenAI
from openai.types.chat import ChatCompletion

from inquestswarm.llm.budget import CallBudget
from inquestswarm.llm.usage import UsageMeter
from inquestswarm.observability import Tracer

logger = logging.getLogger(__name__)

_RETRYABLE = (openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError)


class ModelCallFailed(RuntimeError):
    """A model request failed after the gateway's bounded attempts."""

    def __init__(self, message: str, *, attempts: int, provider_status: int | None) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.provider_status = provider_status


def _status_of(error: Exception) -> int | None:
    return getattr(error, "status_code", None)


class ModelGateway:
    """OpenAI-compatible chat client bound to a shared call budget."""

    def __init__(
        self,
        budget: CallBudget,
        *,
        model: str,
        api_key: str,
        base_url: str = "https://openrouter.ai/api/v1",
        timeout_s: float = 30.0,
        max_attempts: int = 2,
        backoff_s: float = 0.5,
        http_client: httpx.Client | None = None,
        async_http_client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self.budget = budget
        self.model = model
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s
        self.usage = UsageMeter()
        self.tracer = Tracer()  # no-op until the caller installs a real one; every attempt is traced when it does
        self._sleep = sleep
        common: dict[str, Any] = {
            "api_key": api_key,
            "base_url": base_url,
            "timeout": timeout_s,
            "max_retries": 0,  # retries are counted and performed by the gateway
        }
        self._client = OpenAI(http_client=http_client, **common)
        self._aclient = AsyncOpenAI(http_client=async_http_client, **common)

    async def aclose(self) -> None:
        """Close both HTTP clients. Await it in the event loop that made the calls, before that loop ends.

        A pooled connection belongs to its loop. A client left open is closed by its finalizer inside whatever loop runs
        then, which fails with "Event loop is closed". The gateway cannot be used afterwards.
        """
        await self._aclient.close()
        self._client.close()

    def _request(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None,
                 max_tokens: int, temperature: float) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if tools:
            request["tools"] = tools
        return request

    def _delay(self, attempt: int) -> float:
        return self.backoff_s * (2 ** (attempt - 1))

    def _log_success(self, component: str, attempt: int, started: float, resp: ChatCompletion) -> None:
        seconds = time.perf_counter() - started
        usage = resp.usage
        details = getattr(usage, "completion_tokens_details", None)
        reasoning = getattr(details, "reasoning_tokens", None)
        finish = resp.choices[0].finish_reason if resp.choices else None
        if usage is not None:
            self.usage.record(component, prompt=usage.prompt_tokens or 0, completion=usage.completion_tokens or 0,
                              reasoning=reasoning or 0, total=usage.total_tokens or 0, finish_reason=finish,
                              seconds=seconds)
        logger.info(
            "model call ok run_id=%s component=%s model=%s attempt=%d duration_ms=%.0f finish_reason=%s "
            "prompt_tokens=%s completion_tokens=%s reasoning_tokens=%s total_tokens=%s",
            self.budget.run_id, component, self.model, attempt, seconds * 1000, finish,
            usage.prompt_tokens if usage else None, usage.completion_tokens if usage else None, reasoning,
            usage.total_tokens if usage else None,
        )

    def _trace_start(self, component: str, attempt: int, messages: list[dict[str, Any]], request: dict[str, Any]):
        return self.tracer.generation(
            component, model=self.model, messages=messages,
            params={"max_tokens": request["max_tokens"], "temperature": request["temperature"],
                    "tools_offered": len(request.get("tools") or [])},
            metadata={"component": component, "agent": component.split(":", 1)[0], "attempt": attempt,
                      "run_id": self.budget.run_id})

    @staticmethod
    def _trace_ok(generation: Any, started: float, resp: ChatCompletion) -> None:
        usage, message = resp.usage, (resp.choices[0].message if resp.choices else None)
        reasoning = getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
        output = {"content": getattr(message, "content", None),
                  "tool_calls": [{"name": c.function.name, "arguments": c.function.arguments}
                                 for c in (getattr(message, "tool_calls", None) or [])]}
        generation.finish(
            output, usage=({"input": usage.prompt_tokens or 0, "output": usage.completion_tokens or 0,
                            "total": usage.total_tokens or 0} if usage else None),
            metadata={"finish_reason": resp.choices[0].finish_reason if resp.choices else None, "reasoning_tokens": reasoning,
                      "duration_ms": round((time.perf_counter() - started) * 1000)})

    @staticmethod
    def _trace_failed(generation: Any, started: float, error: Exception) -> None:
        status = _status_of(error)
        generation.finish(level="ERROR", message=f"{type(error).__name__} (provider status {status})",
                          metadata={"provider_status": status, "retryable": isinstance(error, _RETRYABLE),
                                    "duration_ms": round((time.perf_counter() - started) * 1000)})

    def _log_failure(self, component: str, attempt: int, started: float, error: Exception) -> None:
        logger.warning(
            "model call failed run_id=%s component=%s model=%s attempt=%d duration_ms=%.0f error=%s status=%s",
            self.budget.run_id, component, self.model, attempt,
            (time.perf_counter() - started) * 1000, type(error).__name__, _status_of(error),
        )

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        component: str,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 512,
        temperature: float = 0.0,
    ) -> ChatCompletion:
        request = self._request(messages, tools, max_tokens, temperature)
        status: int | None = None
        for attempt in range(1, self.max_attempts + 1):
            self.budget.reserve(component=component)
            started = time.perf_counter()
            generation = self._trace_start(component, attempt, messages, request)
            try:
                response = self._client.chat.completions.create(**request)
            except _RETRYABLE as error:
                self._log_failure(component, attempt, started, error)
                self._trace_failed(generation, started, error)
                status = _status_of(error)
            except openai.APIStatusError as error:  # non-retryable (4xx other than 429)
                self._log_failure(component, attempt, started, error)
                self._trace_failed(generation, started, error)
                status = _status_of(error)
                break
            else:
                self._log_success(component, attempt, started, response)
                self._trace_ok(generation, started, response)
                return response
            finally:
                generation.close()  # a cancelled call must not leave an open observation behind
            if attempt < self.max_attempts:
                self._sleep(self._delay(attempt))
        # Raised outside the except blocks on purpose: no __context__ chain to the provider error.
        raise ModelCallFailed(
            f"model request failed (provider status {status})", attempts=attempt, provider_status=status
        )

    async def acomplete(
        self,
        messages: list[dict[str, Any]],
        *,
        component: str,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 512,
        temperature: float = 0.0,
    ) -> ChatCompletion:
        request = self._request(messages, tools, max_tokens, temperature)
        status: int | None = None
        for attempt in range(1, self.max_attempts + 1):
            self.budget.reserve(component=component)
            started = time.perf_counter()
            generation = self._trace_start(component, attempt, messages, request)
            try:
                response = await self._aclient.chat.completions.create(**request)
            except _RETRYABLE as error:
                self._log_failure(component, attempt, started, error)
                self._trace_failed(generation, started, error)
                status = _status_of(error)
            except openai.APIStatusError as error:
                self._log_failure(component, attempt, started, error)
                self._trace_failed(generation, started, error)
                status = _status_of(error)
                break
            else:
                self._log_success(component, attempt, started, response)
                self._trace_ok(generation, started, response)
                return response
            finally:
                generation.close()  # a cancelled call must not leave an open observation behind
            if attempt < self.max_attempts:
                await asyncio.sleep(self._delay(attempt))
        raise ModelCallFailed(
            f"model request failed (provider status {status})", attempts=attempt, provider_status=status
        )
