"""Agent registry: capability cards and runtime discovery.

Each agent publishes a card. A finding's referral names a capability; the Lead resolves it here at
runtime, so the handoff target is a consequence of what an agent actually found and not a fixed edge.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class AgentCard:
    role: str
    title: str
    data_sources: tuple[str, ...]
    cause_families: tuple[str, ...]
    capabilities: tuple[str, ...]
    description: str
    delegable: bool = True

    def line(self) -> str:
        return (f"- {self.role} ({self.title}): {self.description} Capabilities: {', '.join(self.capabilities) or '-'}. "
                f"Data: {', '.join(self.data_sources)}.")


DEFAULT_CARDS: tuple[AgentCard, ...] = (
    AgentCard("lead_investigator", "Lead Investigator", ("case",), (), (),
              "Plans, delegates, decides when to stop, writes the report. No direct data access.", delegable=False),
    AgentCard("sales_analyst", "Sales Analyst", ("sales",), ("scope",), ("order_scope", "sales_refunds"),
              "Which orders and refunds the sales system counts (cancelled, internal test, refunded)."),
    AgentCard("finance_analyst", "Finance Analyst", ("finance",), ("timing_cutoff", "refund_netting", "scope_filter"),
              ("revenue_recognition_timing", "refund_ledger_treatment", "ledger_coverage", "manual_journal_entries"),
              "Timing and value in the ledger: recognition dates, refund booking, orders missing from the ledger, "
              "manual journals."),
    AgentCard("bi_analyst", "BI / Pipeline Analyst", ("bi",), ("duplicate_load", "scope_filter"),
              ("bi_metric_definition", "etl_duplicate_loads"),
              "Metric definitions and the ETL pipeline: duplicate loads, filters in the BI metric."),
    AgentCard("evidence_reviewer", "Evidence Reviewer", ("evidence",), (), (),
              "Accepts or rejects findings and returns targeted feedback. Does not investigate.", delegable=False),
)

_STOP = {"the", "and", "for", "with", "from", "check", "review", "data"}


def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) > 3 and t not in _STOP}


class AgentRegistry:
    def __init__(self, cards: tuple[AgentCard, ...] = DEFAULT_CARDS) -> None:
        self.cards = {c.role: c for c in cards}

    def delegable(self) -> list[AgentCard]:
        return [c for c in self.cards.values() if c.delegable]

    def capabilities(self) -> list[str]:
        return sorted({cap for c in self.delegable() for cap in c.capabilities})

    def lookup(self, capability: str) -> list[AgentCard]:
        """Agents that publish the capability; if none does, those whose capability names share a word with it."""
        exact = [c for c in self.delegable() if capability in c.capabilities]
        if exact:
            return exact
        wanted = _tokens(capability)
        scored = [(len(wanted & _tokens(" ".join(c.capabilities))), c) for c in self.delegable()]
        return [c for score, c in sorted(scored, key=lambda s: -s[0]) if score > 0]

    def describe(self) -> str:
        return "\n".join(c.line() for c in self.cards.values())
