"""CrewAI LLM adapter that routes every CrewAI model call through ModelGateway.

CrewAI calls ``BaseLLM.call``/``acall`` for agent steps, parser-error re-prompts,
context summarisation and agent-level task retries. Implementing only these two
methods on top of the gateway means every one of those calls reserves the shared
budget. CrewAI also wraps ``call`` with its own rate-limit retry; the gateway raises
a neutral ``ModelCallFailed`` (no chained 429), so that wrapper does not retry.
"""

from __future__ import annotations

from typing import Any

from crewai.llms.base_llm import BaseLLM

from inquestswarm.llm.gateway import ModelGateway


_MESSAGE_KEYS = ("role", "content", "tool_calls", "tool_call_id")  # without the last two a tool exchange is unsendable


def _normalise(messages: str | list[Any]) -> list[dict[str, Any]]:
    if isinstance(messages, str):
        return [{"role": "user", "content": messages}]
    return [{k: m[k] for k in _MESSAGE_KEYS if k in m} for m in messages]


def _component(from_agent: Any) -> str:
    role = getattr(from_agent, "role", None)
    return f"crewai:{role}" if role else "crewai"


class BudgetedCrewLLM(BaseLLM):
    llm_type: str = "inquest-budgeted"
    gateway: ModelGateway
    max_completion_tokens: int = 512
    native_tools: bool = False  # True: CrewAI passes tool schemas and receives the model's tool calls
    component: str | None = None  # usage and budget label; by default the CrewAI agent's role
    tool_schemas: dict[str, dict[str, Any]] = {}  # sent instead of CrewAI's own rendering of a tool with that name

    def _request(self, messages: str | list[Any], tools: list[dict[str, Any]] | None, from_agent: Any) -> dict[str, Any]:
        offered = [self.tool_schemas.get(t["function"]["name"], t) for t in tools] if tools and self.native_tools else None
        return {"messages": _normalise(messages), "component": self.component or _component(from_agent),
                "tools": offered, "max_tokens": self.max_completion_tokens}

    @staticmethod
    def _answer(response: Any, offered: bool) -> Any:
        message = response.choices[0].message
        return list(message.tool_calls) if offered and message.tool_calls else message.content or ""

    def call(
        self,
        messages: str | list[Any],
        tools: list[dict[str, Any]] | None = None,
        callbacks: list[Any] | None = None,
        available_functions: dict[str, Any] | None = None,
        from_task: Any = None,
        from_agent: Any = None,
        response_model: Any = None,
    ) -> Any:
        request = self._request(messages, tools, from_agent)
        response = self.gateway.complete(request.pop("messages"), **request)
        return self._answer(response, request["tools"] is not None)

    async def acall(
        self,
        messages: str | list[Any],
        tools: list[dict[str, Any]] | None = None,
        callbacks: list[Any] | None = None,
        available_functions: dict[str, Any] | None = None,
        from_task: Any = None,
        from_agent: Any = None,
        response_model: Any = None,
    ) -> Any:
        request = self._request(messages, tools, from_agent)
        response = await self.gateway.acomplete(request.pop("messages"), **request)
        return self._answer(response, request["tools"] is not None)

    def supports_function_calling(self) -> bool:
        return self.native_tools

    def supports_stop_words(self) -> bool:
        return False

    def get_context_window_size(self) -> int:
        return 8192
