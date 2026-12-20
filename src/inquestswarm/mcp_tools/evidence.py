"""Structured evidence returned by every investigation tool.

An ``Evidence`` object is a typed, hashable record of one tool call: what was read, what
was observed, and which records (order and non-order) the observation rests on. Its ID is
a hash of the tool, its arguments and the observed rows, so the same question over the
same data always yields the same ID.

Row amounts are signed contributions to the case gap, ``reported(A) - reported(B)``.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel, Field

MAX_ROWS = 200


class EvidenceRow(BaseModel):
    observation: str = Field(description="What kind of fact this row is, e.g. recognition_shift")
    record_id: str = Field(description="Primary record: an order ID, or the record itself when no order is linked")
    order_id: str | None = Field(default=None, description="Linked order, if any")
    related_record_ids: list[str] = Field(default_factory=list, description="Other rows the observation rests on")
    amount_cents: int | None = Field(default=None, description="Signed contribution to the gap A-B; null if not applicable")
    values: dict[str, Any] = Field(default_factory=dict, description="Relevant field values")


class Evidence(BaseModel):
    evidence_id: str
    tool: str
    source: str = Field(description="System(s) read: sales, finance, bi, case")
    tables: list[str]
    args: dict[str, Any]
    summary: str
    amount_cents: int | None = Field(default=None, description="Sum of the row amounts")
    row_count: int
    truncated: bool = False
    gap_cents: int | None = Field(default=None, description="Reported gap A-B, when this evidence establishes it")
    residual_cents: int | None = Field(default=None, description="Gap not attributed to any observation (bridge only)")
    rows: list[EvidenceRow]


def evidence_id(tool: str, args: dict[str, Any], rows: list[EvidenceRow]) -> str:
    canonical = json.dumps(
        {"tool": tool, "args": args, "rows": [r.model_dump(mode="json") for r in rows]},
        sort_keys=True, separators=(",", ":"))
    return "EV-" + hashlib.sha256(canonical.encode()).hexdigest()[:12]


def make_evidence(*, tool: str, source: str, tables: list[str], args: dict[str, Any], summary: str,
                  rows: list[EvidenceRow], gap_cents: int | None = None,
                  residual_cents: int | None = None) -> Evidence:
    amounts = [r.amount_cents for r in rows if r.amount_cents is not None]
    return Evidence(
        evidence_id=evidence_id(tool, args, rows), tool=tool, source=source, tables=tables, args=args,
        summary=summary, amount_cents=sum(amounts) if amounts else None, row_count=len(rows),
        truncated=len(rows) > MAX_ROWS, gap_cents=gap_cents, residual_cents=residual_cents,
        rows=rows[:MAX_ROWS])
