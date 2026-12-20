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


def _normalise(messages: str | list[Any]) -> list[dict[str, Any]]:
    if isinstance(messages, str):
        return [{"role": "user", "content": messages}]
    return [{"role": m["role"], "content": m["content"]} for m in messages]


def _component(from_agent: Any) -> str:
    role = getattr(from_agent, "role", None)
    return f"crewai:{role}" if role else "crewai"


class BudgetedCrewLLM(BaseLLM):
    llm_type: str = "inquest-budgeted"
    gateway: ModelGateway
    max_completion_tokens: int = 512

    def call(
        self,
        messages: str | list[Any],
        tools: list[dict[str, Any]] | None = None,
        callbacks: list[Any] | None = None,
        available_functions: dict[str, Any] | None = None,
        from_task: Any = None,
        from_agent: Any = None,
        response_model: Any = None,
    ) -> str:
        response = self.gateway.complete(
            _normalise(messages),
            component=_component(from_agent),
            max_tokens=self.max_completion_tokens,
        )
        return response.choices[0].message.content or ""

    async def acall(
        self,
        messages: str | list[Any],
        tools: list[dict[str, Any]] | None = None,
        callbacks: list[Any] | None = None,
        available_functions: dict[str, Any] | None = None,
        from_task: Any = None,
        from_agent: Any = None,
        response_model: Any = None,
    ) -> str:
        response = await self.gateway.acomplete(
            _normalise(messages),
            component=_component(from_agent),
            max_tokens=self.max_completion_tokens,
        )
        return response.choices[0].message.content or ""

    def supports_function_calling(self) -> bool:
        return False

    def supports_stop_words(self) -> bool:
        return False

    def get_context_window_size(self) -> int:
        return 8192
