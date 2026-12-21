"""Controlled model responses for the five agents (a scripted fake of the provider, not a real model).

It answers like a competent but plain agent would, purely as a function of the conversation it is shown:
it selects tools, reads their results from the messages and builds its answer from them. Knobs inject the
behaviours the tests need (wrong amount, tool misuse, malformed output, latency). It never reads the ground truth.
"""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

from model_fakes import call_tools, say, say_json

SOURCE_AGENT = {"sales": "sales_analyst", "finance": "finance_analyst", "bi": "bi_analyst"}
TOOLS = {
    "sales_analyst": ["sales_record_review"],
    "finance_analyst": ["ledger_recognition_shifts", "ledger_refund_treatment", "ledger_unbooked_orders",
                        "ledger_unlinked_entries"],
    "bi_analyst": ["bi_duplicate_loads"],
}
CASE_ID_RE = r"INV-\d{4}|CUS-\d{6}(?:-[a-z]+)+"
OBS_CAUSE = {"recognition_shift": "timing_cutoff", "refund_not_netted": "refund_netting",
             "not_in_ledger": "scope_filter", "duplicate_rows": "duplicate_load"}
SALES_REFERRAL = {"sales_refunded": "refund_ledger_treatment", "sales_counted": "revenue_recognition_timing",
                  "no_sales_record": "manual_journal_entries", "sales_excluded": "ledger_coverage"}


def tag_of(body: dict[str, Any]) -> tuple[str, str]:
    m = re.match(r"\[agent=(\w+) phase=(\w+)\]", body["messages"][0]["content"])
    assert m, body["messages"][0]["content"][:80]
    return m.group(1), m.group(2)


def user_text(body: dict[str, Any]) -> str:
    return body["messages"][1]["content"]


def block(text: str, marker: str) -> Any:
    m = re.search(rf"^{marker}: (.*)$", text, re.M)
    return json.loads(m.group(1)) if m else None


def tool_results(body: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for m in body["messages"]:
        if m["role"] == "tool":
            data = json.loads(m["content"])
            out.append(data)
    return out


def called(body: dict[str, Any]) -> list[str]:
    return [c["function"]["name"] for m in body["messages"] if m.get("tool_calls") for c in m["tool_calls"]]


class ScriptedAgents:
    def __init__(self, *, latency_s: float = 0.0, plan: list[str] | None = None, bad_plan: bool = False,
                 finance_delta: int = 0, finance_always_wrong: bool = False, reviewer_objects: set[str] | None = None,
                 finance_tries: str | None = None, first_report_wrong: bool = False, dismiss_referrals: bool = False,
                 route_to: str | None = None, sales_capability: str | None = None, no_referrals: bool = False,
                 dismiss_covered_by: str | None = None, sales_overclaims: str | None = None, sales_stubborn: bool = False,
                 finance_withdraws: bool = False, finance_repeats: bool = False, reviewer_invents: bool = False,
                 reviewer_invents_stubborn: bool = False, claim_suffix: str = "",
                 report_always_explained: bool = False, reviewer_needs_rows: bool = False,
                 refer_for_review: str | None = None, sales_skips_check: bool = False,
                 sales_traces: list[str] | None = None) -> None:
        # sales_skips_check: sales answers without looking at any order record; sales_traces: it traces these orders one
        # by one instead of running the sales review
        self.sales_skips_check, self.sales_traces = sales_skips_check, sales_traces
        # refer_for_review: finance hands every cause claim on to whoever publishes this capability (the two-agent comparison)
        self.refer_for_review = refer_for_review
        # no_referrals: sales raises a referral no agent can serve, so the Lead has nothing to route (keeps flows short)
        # sales_overclaims: sales asserts this cause although its tools cannot show it (until told otherwise, unless stubborn)
        self.sales_capability = sales_capability or ("unregistered_capability" if no_referrals else None)
        self.dismiss_covered_by, self.sales_overclaims, self.sales_stubborn = dismiss_covered_by, sales_overclaims, sales_stubborn
        self.finance_withdraws, self.finance_repeats = finance_withdraws, finance_repeats
        # reviewer_invents: the reviewer sends every finding back and asks for evidence IDs that do not exist (run 3);
        # told so, it objects only in words to findings without a cause, unless it is stubborn and repeats the IDs
        self.reviewer_invents, self.reviewer_invents_stubborn = reviewer_invents, reviewer_invents_stubborn
        # report_always_explained: the Lead says `explained` with no findings however often it is sent back (run 4)
        self.report_always_explained = report_always_explained
        # reviewer_needs_rows: the reviewer sends a finding back unless the rows it cites are in its prompt (run 5: "lacks date evidence")
        self.reviewer_needs_rows = reviewer_needs_rows
        self.claim_suffix = claim_suffix  # text appended to every claim (the secret-protection tests plant a canary here)
        self.latency_s, self.plan_override, self.bad_plan = latency_s, plan, bad_plan
        self.finance_delta, self.finance_always_wrong = finance_delta, finance_always_wrong
        self.reviewer_objects, self.finance_tries = set(reviewer_objects or ()), finance_tries
        self.first_report_wrong, self.dismiss_referrals, self.route_to = first_report_wrong, dismiss_referrals, route_to
        self._lock = threading.Lock()
        self.calls: list[tuple[str, str]] = []

    def count(self, role: str, phase: str) -> int:
        with self._lock:
            return sum(1 for c in self.calls if c == (role, phase))

    def __call__(self, body: dict[str, Any], n: int):
        role, phase = tag_of(body)
        with self._lock:
            self.calls.append((role, phase))
        if self.latency_s:
            time.sleep(self.latency_s)
        handler = {"plan": self._plan, "route": self._route, "report": self._report,
                   "critique": self._critique, "investigate": self._investigate}[phase]
        return handler(body, role)

    # --- lead ---------------------------------------------------------------------------------------

    def _plan(self, body, role):
        case_id = re.search(CASE_ID_RE, user_text(body)).group(0)
        results = tool_results(body)
        if not results:
            return call_tools(("get_case", {"case_id": case_id}))
        if self.bad_plan:
            return say("I will think about it")
        sources = [r["values"]["source"] for r in results[0]["sample_rows"] if r["observation"] == "reported_figure"]
        agents = self.plan_override or [SOURCE_AGENT[s] for s in sources]
        return say_json({"hypotheses": ["timing", "scope", "refunds"],
                         "delegations": [{"agent": a, "question": f"Investigate case {case_id} from your system's view."}
                                         for a in agents]})

    def _route(self, body, role):
        decisions = []
        for r in block(user_text(body), "REFERRALS_JSON"):
            target = self.route_to or (r["candidates"][0] if r["candidates"] else None)
            if self.dismiss_referrals or target is None:
                decisions.append({"referral_id": r["referral_id"], "action": "dismiss", "reason": "already covered",
                                  "covered_by": self.dismiss_covered_by})
            else:
                decisions.append({"referral_id": r["referral_id"], "action": "delegate", "agent": target,
                                  "question": f"Follow up on {r['evidence_id']}: {r['reason']}", "reason": "needed"})
        return say_json({"decisions": decisions})

    def _report(self, body, role):
        text = user_text(body)
        gap, accepted = int(re.search(r"CASE_GAP_CENTS: (-?\d+)", text).group(1)), block(text, "ACCEPTED_FINDINGS_JSON")
        causal = list({f["cause"]: f for f in accepted if f["cause"]}.values())  # one finding per cause
        explained = sum(f["amount_cents"] for f in causal)
        if self.report_always_explained:
            return say_json({"outcome": "explained", "include_findings": [], "narrative": "The gap is explained.", "limitations": []})
        if self.first_report_wrong and "previous report was inconsistent" not in text:
            return say_json({"outcome": "explained", "include_findings": [], "narrative": "wrong", "limitations": []})
        if causal and gap - explained == 0:
            outcome = "explained"
        elif not causal and abs(gap) <= 5_000:
            outcome = "no_discrepancy"
        else:
            outcome = "insufficient_evidence"
        return say_json({"outcome": outcome, "include_findings": [f["finding_id"] for f in causal],
                         "narrative": f"{outcome}: scripted conclusion", "limitations": []})

    # --- reviewer -----------------------------------------------------------------------------------

    def _critique(self, body, role):
        findings = block(user_text(body), "FINDINGS_JSON")
        ids = {f["finding_id"] for f in findings}
        verdicts = []
        if self.reviewer_needs_rows:
            shown = {e["evidence_id"]: e for e in block(user_text(body), "CITED_EVIDENCE_JSON") or []}
            for f in findings:
                seen = [shown.get(i) for i in f["evidence_ids"]]
                if f["cause"] and not all(e and any(r["values"] for r in e["sample_rows"]) for e in seen):
                    verdicts.append({"finding_id": f["finding_id"], "verdict": "revise", "reason": "lacks date evidence",
                                     "required_evidence": ["ledger rows with the recognition dates"]})
            return say_json({"verdicts": verdicts, "notes": "scripted critique that reads the cited rows"})
        if self.reviewer_invents:
            told_off = any("Your reply was invalid" in (m.get("content") or "") for m in body["messages"] if m["role"] == "user")
            for f in findings:
                if not told_off or self.reviewer_invents_stubborn:
                    verdicts.append({"finding_id": f["finding_id"], "verdict": "revise", "reason": "no refund evidence shown",
                                     "required_evidence": ["EV-REFUND-001"]})
                elif f["cause"] is None:
                    verdicts.append({"finding_id": f["finding_id"], "verdict": "revise", "reason": "no refund evidence shown",
                                     "required_evidence": ["refund records from the ledger"]})
            return say_json({"verdicts": verdicts, "notes": "scripted critique"})
        with self._lock:
            for fid in sorted(ids & self.reviewer_objects):
                self.reviewer_objects.discard(fid)  # object once
                verdicts.append({"finding_id": fid, "verdict": "revise", "reason": "claim goes beyond the evidence",
                                 "required_evidence": ["a record-level check"]})
        return say_json({"verdicts": verdicts, "notes": "scripted critique"})

    # --- specialists --------------------------------------------------------------------------------

    def _sales_without_review(self, body):
        seen = [r["evidence_id"] for r in tool_results(body) if "error" not in r]
        remaining = (self.sales_traces or [])[len(called(body)):]
        if remaining:
            return call_tools(*[("trace_order", {"order_id": o}) for o in remaining[:3]])
        claim = "traced the order records" if seen else "the sales figure looks plausible"
        return say_json({"summary": "sales done", "findings": [{"cause": None, "claim": claim, "amount_cents": None,
                                                               "evidence_ids": seen, "confidence": "medium", "referral": None}]})

    def _investigate(self, body, role):
        case_id = re.search(CASE_ID_RE, user_text(body)).group(0)
        done = called(body)
        if role == "sales_analyst" and (self.sales_skips_check or self.sales_traces is not None):
            return self._sales_without_review(body)
        todo = [t for t in TOOLS[role] if t not in done]
        if role == "finance_analyst" and self.finance_tries and self.finance_tries not in done:
            return call_tools((self.finance_tries, {"case_id": case_id}))
        if todo:
            return call_tools(*[(t, {"case_id": case_id}) for t in todo[:3]])
        revision = "REVIEWER_FEEDBACK:" in user_text(body)
        previous = block(user_text(body), "PREVIOUS_FINDING_JSON")
        if revision and role == "finance_analyst" and self.finance_withdraws:
            with self._lock:
                once, self.finance_withdraws = self.finance_withdraws, False
            if once:
                return say_json({"summary": "withdrawn", "findings": [], "withdrawn": [
                    {"finding_id": previous["finding_id"], "reason": "my evidence does not support the amount"}]})
        findings, unavailable = [], []
        for r in tool_results(body):
            if "error" in r:
                unavailable.append(r["error"][:80])
                continue
            if r["row_count"] == 0:
                continue
            obs = r["sample_rows"][0]["observation"]
            if role == "sales_analyst" and self.sales_overclaims and (
                    self.sales_stubborn or not any("Your reply was invalid" in (m.get("content") or "")
                                                   for m in body["messages"] if m["role"] == "user")):
                findings.append({"cause": self.sales_overclaims, "claim": f"sales side shows {obs}",
                                 "amount_cents": r["amount_cents"], "evidence_ids": [r["evidence_id"]],
                                 "confidence": "high", "referral": None})
            elif role == "sales_analyst":
                findings.append({"cause": None, "claim": f"sales side shows {obs}", "amount_cents": None,
                                 "evidence_ids": [r["evidence_id"]], "confidence": "medium",
                                 "referral": {"capability": self.sales_capability or SALES_REFERRAL[obs], "reason": f"sales shows {obs} records; "
                                              "the other system must explain them", "evidence_id": r["evidence_id"]}})
            elif obs in OBS_CAUSE:
                amount = r["amount_cents"]
                if role == "finance_analyst" and self.finance_repeats and revision:
                    amount = previous["amount_cents"]  # defends the same number unchanged
                elif role == "finance_analyst" and self.finance_always_wrong and revision:
                    amount += self.finance_delta + 10 * previous["version"]  # a different wrong number each time
                elif role == "finance_analyst" and not revision:
                    amount += self.finance_delta
                referral = None if self.refer_for_review is None else {
                    "capability": self.refer_for_review, "reason": "verify this claim", "evidence_id": r["evidence_id"]}
                findings.append({"cause": OBS_CAUSE[obs], "claim": f"{r['row_count']} record(s) of {obs}{self.claim_suffix}",
                                 "amount_cents": amount, "evidence_ids": [r["evidence_id"]], "confidence": "high",
                                 "referral": referral})
            else:
                findings.append({"cause": None, "claim": f"{obs}: records that no order explains", "amount_cents": None,
                                 "evidence_ids": [r["evidence_id"]], "confidence": "medium", "referral": None})
        return say_json({"summary": f"{role} done", "findings": findings, "unavailable": unavailable})
