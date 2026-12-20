"""Aggregate token usage, truncation and model time of the successful model calls of one run.

Failed attempts return no usage and count only against the call budget. All updates take a lock, so one
meter is safe to share between asyncio tasks and worker threads.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace


@dataclass
class UsageTotals:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0  # part of completion_tokens, when the provider reports it
    total_tokens: int = 0
    truncated_replies: int = 0  # finish_reason == "length": the reply hit the output limit
    model_seconds: float = 0.0  # summed over calls; exceeds wall time when calls overlap

    def add(self, other: UsageTotals) -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))


class UsageMeter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total = UsageTotals()
        self._by_agent: dict[str, UsageTotals] = {}

    def record(self, component: str, *, prompt: int, completion: int, reasoning: int, total: int,
               finish_reason: str | None, seconds: float) -> None:
        call = UsageTotals(1, prompt, completion, reasoning, total, int(finish_reason == "length"), seconds)
        agent = component.split(":", 1)[0]
        with self._lock:
            self._total.add(call)
            self._by_agent.setdefault(agent, UsageTotals()).add(call)

    @property
    def total(self) -> UsageTotals:
        with self._lock:
            return replace(self._total)

    def by_agent(self) -> dict[str, UsageTotals]:
        with self._lock:
            return {k: replace(v) for k, v in sorted(self._by_agent.items())}
