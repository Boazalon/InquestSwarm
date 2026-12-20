"""Shared, concurrency-safe allowance of model-call attempts.

Every HTTP attempt to the model provider, including retries and framework-internal
calls, must reserve one unit here before it is sent. The lock is held only for the
counter update (no I/O), so one instance is safe to share between asyncio tasks,
LangGraph's thread pool for parallel nodes, and CrewAI worker threads.
"""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)


class BudgetExhausted(RuntimeError):
    """Raised when a call is attempted after the shared allowance is used up."""


class CallBudget:
    """Counts model-call attempts against a fixed limit."""

    def __init__(self, limit: int, *, run_id: str = "-") -> None:
        if limit < 0:
            raise ValueError("limit must be non-negative")
        self._limit = limit
        self._used = 0
        self._denied = 0
        self._lock = threading.Lock()
        self.run_id = run_id

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    @property
    def denied(self) -> int:
        with self._lock:
            return self._denied

    @property
    def remaining(self) -> int:
        with self._lock:
            return self._limit - self._used

    def reserve(self, *, component: str) -> int:
        """Reserve one call attempt and return its sequence number (1-based).

        Raises BudgetExhausted without reserving anything if the limit is reached.
        """
        with self._lock:
            if self._used >= self._limit:
                self._denied += 1
                exhausted = True
                used = self._used
            else:
                self._used += 1
                exhausted = False
                used = self._used
        if exhausted:
            logger.warning(
                "budget exhausted run_id=%s component=%s used=%d limit=%d",
                self.run_id, component, used, self._limit,
            )
            raise BudgetExhausted(f"model-call budget of {self._limit} attempts is used up")
        logger.debug(
            "budget reserved run_id=%s component=%s used=%d limit=%d",
            self.run_id, component, used, self._limit,
        )
        return used
