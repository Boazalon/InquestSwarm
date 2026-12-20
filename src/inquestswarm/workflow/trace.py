"""Run trace: every notable step becomes one event that is logged, kept and shown as progress.

The trace is the evidence for discovery, delegation, concurrency, review and failure behaviour. One
``run_id`` ties it to the CLI output and the logs.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from inquestswarm.observability import SPANNED_EVENTS, Tracer

logger = logging.getLogger("inquestswarm.workflow")


@dataclass(frozen=True)
class TraceEvent:
    t: float  # seconds since the run started
    kind: str
    agent: str
    task_id: str
    detail: dict[str, Any] = field(default_factory=dict)


WARNING_EVENTS = frozenset({"tool_failed", "task_failed", "budget_exhausted", "output_invalid", "tool_denied", "plan_fallback",
                            "route_fallback", "outcome_corrected"})


class Emitter:
    def __init__(self, run_id: str, sink: Callable[[TraceEvent], None] | None = None, tracer: Tracer | None = None) -> None:
        self.run_id = run_id
        self.events: list[TraceEvent] = []
        self._sink = sink
        self._tracer = tracer or Tracer()
        self._t0 = time.perf_counter()

    def now(self) -> float:
        return time.perf_counter() - self._t0

    def emit(self, kind: str, *, agent: str = "-", task_id: str = "-", **detail: Any) -> TraceEvent:
        event = TraceEvent(round(self.now(), 3), kind, agent, task_id, detail)
        self.events.append(event)
        level = logging.WARNING if kind in WARNING_EVENTS else logging.INFO
        logger.log(level, "run_id=%s event=%s agent=%s task=%s t=%.3f %s", self.run_id, kind, agent, task_id,
                   event.t, " ".join(f"{k}={v!r}" for k, v in detail.items()))
        if kind not in SPANNED_EVENTS:  # the rest of the trace already holds the events that have a span of their own
            self._tracer.event(kind, level="WARNING" if kind in WARNING_EVENTS else None, agent=agent, task_id=task_id,
                               t=event.t, **detail)
        if self._sink is not None:
            try:
                self._sink(event)
            except Exception:  # a broken progress display must never break an investigation
                logger.exception("run_id=%s progress sink failed", self.run_id)
        return event
