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

# What each tool can observe about records (the ``EvidenceRow.observation`` values it returns). An agent may claim a
# cause only if one of its tools can produce the rows that show it; a test checks this table against the real tools.
TOOL_OBSERVATIONS: dict[str, frozenset[str]] = {
    "get_case": frozenset({"reported_figure"}),
    "trace_order": frozenset({"order_record"}),
    "sales_record_review": frozenset({"sales_refunded", "sales_excluded", "sales_counted", "no_sales_record"}),
    "ledger_recognition_shifts": frozenset({"recognition_shift"}),
    "ledger_refund_treatment": frozenset({"refund_not_netted"}),
    "ledger_unbooked_orders": frozenset({"not_in_ledger"}),
    "ledger_unlinked_entries": frozenset({"unlinked_entry"}),
    "bi_duplicate_loads": frozenset({"duplicate_rows"}),
    "compute_bridge": frozenset({"duplicate_rows", "not_in_ledger", "recognition_shift", "refund_not_netted",
                                 "unlinked_entry"}),
}
