"""Read-only investigation tools served over MCP (stdio).

    python -m inquestswarm.mcp_tools.server --db data/inquest.db

Design rules
- Every tool is typed, takes only IDs (no free-form SQL) and returns a structured ``Evidence``.
- The database is opened read-only for every call.
- stdout belongs to the MCP protocol; all logs go to stderr, tagged with ``INQUEST_RUN_ID``.
- Controlled tool failure: ``INQUEST_FAULT=<tool_name>[:error]`` makes that one tool fail with a
  clear error on every call. An unknown tool name aborts startup, so a typo cannot silently
  turn a fault test into a passing run.
"""

from __future__ import annotations

import argparse
import functools
import logging
import os
import sys
import time
from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from inquestswarm.mcp_tools import reconcile
from inquestswarm.mcp_tools.evidence import Evidence

logger = logging.getLogger("inquestswarm.mcp_server")

CaseId = Annotated[str, Field(pattern=r"^(INV-\d{4}|CUS-\d{6}-[a-z]+-[a-z]+(-verify)?)$",
                              description="Investigation case ID exactly as given, e.g. INV-1001")]
OrderId = Annotated[str, Field(pattern=r"^ORD-\d{6}-\d{4}$", description="Order ID, e.g. ORD-202501-0007")]
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

mcp = FastMCP("inquestswarm", instructions=(
    "Read-only tools over the sales system, finance ledger and BI fact table of a fictional company. "
    "Amounts are integer cents. Evidence amounts are signed contributions to the case gap "
    "A-B (figure A minus figure B)."))

_db_path: str | None = None
TOOLS: dict[str, Callable[..., Evidence]] = {}


class InjectedFault(RuntimeError):
    """Raised by a tool that INQUEST_FAULT targets."""


def parse_fault(spec: str, known_tools: set[str]) -> tuple[str, str] | None:
    """``"tool"`` or ``"tool:error"`` -> (tool, mode). Empty -> None. Unknown tool or mode -> ValueError."""
    spec = spec.strip()
    if not spec:
        return None
    tool, _, mode = spec.partition(":")
    mode = mode or "error"
    if tool not in known_tools:
        raise ValueError(f"INQUEST_FAULT names unknown tool {tool!r}; known: {sorted(known_tools)}")
    if mode != "error":
        raise ValueError(f"INQUEST_FAULT mode {mode!r} is not supported (only 'error')")
    return tool, mode


def investigation_tool(description: str) -> Callable[[Callable[..., Evidence]], Callable[..., Evidence]]:
    """Register a read-only tool with logging, timing and the controlled-fault hook."""

    def decorate(fn: Callable[..., Evidence]) -> Callable[..., Evidence]:
        @functools.wraps(fn)
        def wrapper(**kwargs: Any) -> Evidence:
            started = time.perf_counter()
            fault = parse_fault(os.environ.get("INQUEST_FAULT", ""), set(TOOLS))
            try:
                if fault and fault[0] == fn.__name__:
                    logger.error("tool=%s outcome=fault_injected fault_mode=%s", fn.__name__, fault[1])
                    raise InjectedFault(f"controlled fault injected into {fn.__name__}")
                conn = reconcile.open_readonly(_require_db())
                try:
                    evidence = fn(conn, **kwargs)
                finally:
                    conn.close()
            except InjectedFault:
                raise
            except Exception as exc:
                logger.error("tool=%s args=%s outcome=error duration_ms=%.1f error=%r", fn.__name__, kwargs,
                             (time.perf_counter() - started) * 1000, exc)
                raise
            logger.info("tool=%s args=%s outcome=ok evidence_id=%s rows=%d duration_ms=%.1f", fn.__name__, kwargs,
                        evidence.evidence_id, evidence.row_count, (time.perf_counter() - started) * 1000)
            return evidence

        # FastMCP introspects the public signature: hide the injected connection parameter.
        wrapper.__signature__ = _without_first_param(fn)  # type: ignore[attr-defined]
        wrapper.__doc__ = description
        mcp.tool(name=fn.__name__, description=description, annotations=READ_ONLY)(wrapper)
        TOOLS[fn.__name__] = wrapper
        return wrapper

    return decorate


def _without_first_param(fn: Callable[..., Any]):
    """Public signature of a tool: drop the injected connection, resolve string annotations."""
    import inspect
    import typing

    hints = typing.get_type_hints(fn, include_extras=True)
    params = [p.replace(annotation=hints[p.name]) for p in list(inspect.signature(fn).parameters.values())[1:]]
    return inspect.Signature(params, return_annotation=Evidence)


def _require_db() -> str:
    if _db_path is None:
        raise RuntimeError("server started without --db")
    return _db_path


# --- tools -------------------------------------------------------------------------------------

@investigation_tool("Case brief: the two reported figures, their metric definitions and the gap A-B. Start here.")
def get_case(conn, case_id: CaseId) -> Evidence:
    return reconcile.case_evidence(conn, case_id)


@investigation_tool("Deterministic reconciliation of the case gap. Attributes each differing record once, in a fixed "
                    "precedence order, and reports the unexplained residual.")
def compute_bridge(conn, case_id: CaseId) -> Evidence:
    return reconcile.bridge_evidence(conn, case_id)


@investigation_tool("Sales: how the sales system treats each record that differs between the two figures "
                    "(refunded, cancelled or test, plainly counted, or not a sales order).")
def sales_record_review(conn, case_id: CaseId) -> Evidence:
    return reconcile.sales_review_evidence(conn, case_id)


@investigation_tool("Every row that sales, ledger and BI hold for one order.")
def trace_order(conn, order_id: OrderId) -> Evidence:
    return reconcile.trace_evidence(conn, order_id)


@investigation_tool("Ledger: differing orders whose revenue is recognized in a different month than they were placed.")
def ledger_recognition_shifts(conn, case_id: CaseId) -> Evidence:
    return reconcile.detect(conn, case_id, "recognition_shift", tool="ledger_recognition_shifts", source="finance",
                            tables=["ledger_entries", "sales_orders"], what="recognized in a different month than ordered")


@investigation_tool("Ledger: differing orders with a sales refund that has no matching contra-revenue ledger entry.")
def ledger_refund_treatment(conn, case_id: CaseId) -> Evidence:
    return reconcile.detect(conn, case_id, "refund_not_netted", tool="ledger_refund_treatment", source="finance",
                            tables=["ledger_entries", "sales_refunds"], what="refunded without a netted ledger entry")


@investigation_tool("Ledger: differing completed orders that have no ledger revenue entry at all, with order flags.")
def ledger_unbooked_orders(conn, case_id: CaseId) -> Evidence:
    return reconcile.detect(conn, case_id, "not_in_ledger", tool="ledger_unbooked_orders", source="finance",
                            tables=["ledger_entries", "sales_orders", "bi_fact_orders"], what="absent from the ledger")


@investigation_tool("Ledger: differing entries that are linked to no order (for example manual journals).")
def ledger_unlinked_entries(conn, case_id: CaseId) -> Evidence:
    return reconcile.detect(conn, case_id, "unlinked_entry", tool="ledger_unlinked_entries", source="finance",
                            tables=["ledger_entries"], what="not linked to any order")


@investigation_tool("BI: differing orders that the ETL loaded more than once.")
def bi_duplicate_loads(conn, case_id: CaseId) -> Evidence:
    return reconcile.detect(conn, case_id, "duplicate_rows", tool="bi_duplicate_loads", source="bi",
                            tables=["bi_fact_orders", "etl_loads"], what="loaded more than once into BI")


def main(argv: list[str] | None = None) -> int:
    global _db_path
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True)
    args = parser.parse_args(argv)
    run_id = os.environ.get("INQUEST_RUN_ID", "-")
    # force=True: FastMCP installs its own root handler on import; ours carries the run ID.
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, force=True,
                        format=f"%(asctime)s %(levelname)s %(name)s run_id={run_id} %(message)s")
    reconcile.open_readonly(args.db).close()  # fail fast if the database is missing
    parse_fault(os.environ.get("INQUEST_FAULT", ""), set(TOOLS))  # fail fast on a bad fault spec
    _db_path = args.db
    logger.info("server_start tools=%s fault=%r", sorted(TOOLS), os.environ.get("INQUEST_FAULT", ""))
    mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
