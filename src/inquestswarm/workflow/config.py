"""Bounds and switches of one investigation run."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class WorkflowConfig:
    max_task_steps: int = 5  # model calls per agent task, including the final answer
    max_repairs: int = 1  # extra model calls to repair a malformed final answer
    max_tool_calls_per_reply: int = 3
    max_rounds: int = 2  # feedback-driven revision rounds (architecture section 5)
    max_referral_waves: int = 2
    max_tasks: int = 12
    max_tokens: int = 1400  # output-token limit per model call
    max_tokens_cap: int = 2048  # a reply cut off by the limit is retried with a doubled limit, never above this
    sample_rows: int = 8  # evidence rows shown to a model; it never sees full tables
    controlled_flaw: bool = False  # explicit demonstration of revision, always labelled in state, logs and report

    @classmethod
    def from_env(cls, **overrides: object) -> WorkflowConfig:
        flaw = os.environ.get("INQUEST_CONTROLLED_FLAW", "").strip().lower() in {"1", "true", "yes"}
        return cls(**{"controlled_flaw": flaw, **overrides})  # type: ignore[arg-type]
