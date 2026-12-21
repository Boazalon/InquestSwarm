"""RECONSTRUCTION, made after the run: the request each S3 reviewer received, rebuilt from the saved findings and the same
MCP tools. Offline, no model call. It is not the original request; that one is in the Langfuse trace.

    uv run python docs/evidence/comparison/cmp-20261221-131646-aa03/analysis-s3-reviewer-request.py
"""
import asyncio, difflib, json
from inquestswarm.comparison.case_run import ANALYST, REVIEWER, CaseRun
from inquestswarm.mcp_tools.client import McpToolbox
from inquestswarm.workflow.state import Finding

R = "docs/evidence/comparison/cmp-20261221-131646-aa03/results.json"
runs = {r["framework"]: r for r in json.load(open(R))["runs"] if r["scenario"] == "S3"}

async def main():
    prompts = {}
    async with McpToolbox.open("data/inquest.db", run_id="rebuild", errlog=open("/dev/null", "w")) as box:
        for name, r in runs.items():
            first = Finding(**next(f for f in r["findings"] if f["version"] == 1))
            run = CaseRun("INV-1003", run_id="rebuild")
            for tool in ("get_case", "ledger_recognition_shifts", "ledger_refund_treatment", "ledger_unbooked_orders"):
                run.store(await box.for_role(ANALYST).call(tool, case_id="INV-1003"), agent=ANALYST)
            run.findings[first.key] = first
            req = run.review_request(await box.for_role(REVIEWER).call("compute_bridge", case_id="INV-1003"))
            prompts[name] = req
            print(f"== {name} claim: {first.claim}\n   referral reason: {first.referral.reason}\n   confidence: {first.confidence}")
    a, b = prompts["langgraph"], prompts["crewai"]
    print("\nsystem identical:", a.system == b.system, "| evidence ids:", sorted(a.known_ids) == sorted(b.known_ids))
    print("\n".join(difflib.unified_diff(a.user.split("\n"), b.user.split("\n"), "langgraph", "crewai", n=0, lineterm="")))

asyncio.run(main())
