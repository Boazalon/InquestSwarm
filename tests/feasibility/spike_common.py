"""Shared pieces of the offline framework feasibility spike.

Not production code: a minimal agent registry, a finding-driven handoff rule and a
scripted fake model, used identically by the LangGraph and CrewAI spikes.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from conftest import FAKE_KEY, completion

from inquestswarm.llm import CallBudget, ModelGateway

ANALYST = "Finance Analyst"
REVIEWER = "Evidence Reviewer"
BI = "BI Pipeline Analyst"

# Capability cards. The handoff target is looked up here at runtime from the
# referral inside the analyst's finding; there is no fixed analyst->X edge.
AGENT_REGISTRY: list[dict[str, Any]] = [
    {"agent": REVIEWER, "capabilities": ["evidence_review"]},
    {"agent": BI, "capabilities": ["pipeline_check"]},
]


def resolve(capability: str | None) -> str | None:
    for card in AGENT_REGISTRY:
        if capability in card["capabilities"]:
            return card["agent"]
    return None


def parse_json(text: str) -> dict[str, Any]:
    return json.loads(text[text.index("{"): text.rindex("}") + 1])


def system_prompt(role: str) -> dict[str, str]:
    # Same opening as CrewAI's generated system prompt, so one fake model serves both.
    return {"role": "system", "content": f"You are {role}. Respond with a JSON final answer."}


def role_of(body: dict[str, Any]) -> str:
    system = body["messages"][0]["content"]
    for role in (ANALYST, REVIEWER, BI):
        if system.startswith(f"You are {role}."):
            return role
    raise AssertionError(f"unexpected system prompt: {system[:80]!r}")


class ScriptedModel:
    """Fake model: answers per role and records the interval of every request."""

    def __init__(self, referral: str = "evidence_review", latency_s: float = 0.0) -> None:
        self.referral = referral
        self.latency_s = latency_s
        self.intervals: list[tuple[float, float]] = []
        self.roles: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, body: dict[str, Any], n: int):
        started = time.perf_counter()
        role = role_of(body)
        time.sleep(self.latency_s)
        answer = {
            ANALYST: {"finding": "refunds booked net in ledger", "referral": self.referral},
            REVIEWER: {"verdict": "accept"},
            BI: {"check": "no duplicate ETL load"},
        }[role]
        with self._lock:
            self.roles.append(role)
            self.intervals.append((started, time.perf_counter()))
        return completion(f"Thought: done\nFinal Answer: {json.dumps(answer)}")


def make_gateway(provider, budget: CallBudget, **kwargs: Any) -> ModelGateway:
    defaults: dict[str, Any] = {"max_attempts": 1, "backoff_s": 0, "sleep": lambda _s: None}
    defaults.update(kwargs)
    return ModelGateway(
        budget,
        model="fake/model",
        api_key=FAKE_KEY,
        base_url="http://fake-provider.test/v1",
        http_client=provider.sync_client(),
        async_http_client=provider.async_client(),
        **defaults,
    )


def assert_overlap(intervals: list[tuple[float, float]]) -> None:
    """Two or more requests were in flight at the same time."""
    assert len(intervals) >= 2
    latest_start = max(s for s, _ in intervals)
    earliest_end = min(e for _, e in intervals)
    assert latest_start < earliest_end, f"requests did not overlap: {intervals}"
