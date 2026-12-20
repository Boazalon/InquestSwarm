"""Role-specific tool allowlists (least privilege), enforced by the client.

The coordinator has no direct data access: it can read the case and the bridge, and must
delegate everything else. Each specialist keeps to its own system. ``get_case`` is shared
because every role needs the brief and the metric definitions (for example the BI definition
that explains a scope difference).
"""

from __future__ import annotations

ROLE_TOOLS: dict[str, frozenset[str]] = {
    "lead_investigator": frozenset({"get_case", "compute_bridge"}),
    "sales_analyst": frozenset({"get_case", "trace_order", "sales_record_review"}),
    "finance_analyst": frozenset({
        "get_case", "trace_order", "ledger_recognition_shifts", "ledger_refund_treatment",
        "ledger_unbooked_orders", "ledger_unlinked_entries"}),
    "bi_analyst": frozenset({"get_case", "trace_order", "bi_duplicate_loads"}),
    "evidence_reviewer": frozenset({"get_case", "trace_order", "compute_bridge"}),
}
