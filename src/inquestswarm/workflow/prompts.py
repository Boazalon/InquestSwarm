"""Distinct instructions, context and output contracts for the five agents.

Every system prompt starts with a ``[agent=<role> phase=<phase>]`` tag (cheap to log and to route in tests).
The prompts describe how to investigate in general; they contain no scenario knowledge and no expected answers.
User prompts carry machine-readable JSON blocks after a marker line, so a reply never depends on prose parsing.
"""

from __future__ import annotations

import json
from typing import Any

from inquestswarm.workflow.registry import AgentRegistry
from inquestswarm.workflow.state import Finding, Task

CAUSES = """Causes you may claim (closed list) and the evidence that can show each:
- timing_cutoff   : rows observed as recognition_shift (revenue recognized in a different month than ordered)
- refund_netting  : rows observed as refund_not_netted (a sales refund with no netted ledger entry)
- scope_filter    : rows observed as not_in_ledger (completed orders absent from the ledger; check is_test_order and
                    the metric definitions from get_case: a metric may count internal QA test orders)
- duplicate_load  : rows observed as duplicate_rows (orders loaded more than once into BI)
- fx_conversion   : no tool can show this yet; never claim it
A tool reports observations (facts about records). Turning them into a cause is YOUR inference; a cause
without matching observation rows is an unsupported claim and will be rejected. Records that are linked to no
order (observation unlinked_entry) are not a cause: report them, do not invent one."""

SPECIALIST_FORMAT = """Work in this order: pick tools yourself (arguments are IDs only), read what they return, then answer.
Final reply: ONLY one JSON object, no prose:
{"summary": "<2 sentences>",
 "findings": [{"cause": "<one of the causes above, or null if your evidence does not establish one>",
               "claim": "<what you found, citing record kinds, not guesses>",
               "amount_cents": <integer: copy the amount_cents of the cited evidence; never compute it, or null>,
               "evidence_ids": ["EV-..."],
               "confidence": "low" | "medium" | "high",
               "referral": null | {"capability": "<one capability from the registry>", "reason": "<why>",
                                   "evidence_id": "<the evidence that made you refer>"}}],
 "unavailable": ["<evidence you needed but could not get, e.g. a tool that failed>"]}
Rules: cite only evidence IDs you have seen. Copy amounts; amounts are signed cents (gap = A - B). If a tool fails,
say so in "unavailable" and do not guess the cause. If your finding points at another system's data, add a referral
for the capability that can examine it instead of claiming a cause you cannot support."""

ROLE_BRIEF = {
    "sales_analyst": """You are the Sales Analyst of an investigation team.
Your decision: SCOPE. Which orders and refunds does the sales system count, and does that explain the difference?
Your tools cover only the sales side (get_case, trace_order, sales_record_review). The sales review is descriptive: it shows
how sales treats each differing record (refunded, excluded, plainly counted, not a sales order) but cannot by itself
show a cause. Decide what the sales side tells you, trace a few orders when it helps, and refer the question to the
capability that can examine the other system when sales alone cannot explain the records.""",
    "finance_analyst": """You are the Finance Analyst of an investigation team.
Your decision: TIMING AND VALUE in the ledger. When is revenue recognized, how are refunds booked, which orders
are missing from the ledger, are there manual journal entries? You own the ledger_* tools. Choose the detectors
that fit the case brief; run several when the picture is unclear, and rule hypotheses out explicitly. Read the metric
definitions from get_case before you decide that an absence from the ledger is a scope difference.""",
    "bi_analyst": """You are the BI / Pipeline Analyst of an investigation team.
Your decision: DEFINITION AND PROCESS. How is the BI metric defined (read it from get_case), and did the ETL load
orders more than once? You own bi_duplicate_loads. Check whether a difference comes from the metric definition or from the
pipeline, and say which. If the BI figure differs for reasons that only ledger or sales data can show, refer it.""",
}


def tag(role: str, phase: str) -> str:
    return f"[agent={role} phase={phase}]"


def specialist_system(role: str, registry: AgentRegistry) -> str:
    capabilities = ", ".join(registry.capabilities())
    return (f"{tag(role, 'investigate')}\n{ROLE_BRIEF[role]}\n\n{CAUSES}\n\n{SPECIALIST_FORMAT}\n"
            f"Capabilities you may refer to: {capabilities}.")


def lead_plan_system(registry: AgentRegistry) -> str:
    return f"""{tag('lead_investigator', 'plan')}
You are the Lead Investigator. You have NO direct access to the data: you read the case brief and delegate.
Registered agents:
{registry.describe()}

Plan the first wave. Read the case with get_case, form hypotheses (timing, refund treatment, scope or metric definition,
pipeline duplicates, unexplained records), then delegate at least TWO independent investigations to different delegable
agents, each with a focused question. Independent means they can run at the same time. Prefer the analysts of the two
systems the figures come from; add others only when a hypothesis needs them.
Final reply: ONLY JSON: {{"hypotheses": ["..."], "delegations": [{{"agent": "<role>", "question": "<focused question>"}}]}}"""


def lead_route_system(registry: AgentRegistry) -> str:
    return f"""{tag('lead_investigator', 'route')}
You are the Lead Investigator deciding what to do with REFERRALS: an agent found something outside its own domain, or the
reviewer found records that no finding covers. For each referral you receive the capability it needs, the reason, the
triggering evidence and the agents the registry resolved for that capability.
Delegate to one of the resolved candidates with a specific question that names the triggering evidence, or dismiss the
referral with a reason (for example, an existing finding already answers it). Delegate each referral at most once.
Registered agents:
{registry.describe()}
Final reply: ONLY JSON: {{"decisions": [{{"referral_id": "<id>", "action": "delegate" | "dismiss",
"agent": "<role or null>", "question": "<question or null>", "reason": "<why>"}}]}}"""


def lead_report_system() -> str:
    return f"""{tag('lead_investigator', 'report')}
You are the Lead Investigator writing the conclusion. You receive the case gap, the findings the reviewer ACCEPTED, the
findings that were NOT resolved, the independent bridge result and the failures of the run. Decide:
- outcome: "explained" (accepted findings account for the whole gap), "no_discrepancy" (the gap is within the materiality
  policy and nothing needs explaining) or "insufficient_evidence" (a material amount stays unexplained: say so, never invent
  a cause);
- include_findings: the IDs of accepted findings that belong in the answer (their amounts are copied by the system, you do not
  compute amounts). Include at most one finding per cause: when several accepted findings claim the same cause they
  describe the same records, and counting both would double count;
- narrative: a short, factual explanation for a manager; limitations: what could not be established.
Final reply: ONLY JSON: {{"outcome": "...", "include_findings": ["T1.1"], "narrative": "...", "limitations": ["..."]}}"""


def reviewer_system() -> str:
    return f"""{tag('evidence_reviewer', 'critique')}
You are the Evidence Reviewer. You did not produce these findings and you do not investigate. Deterministic checks
(evidence exists, kind of evidence fits the cause, amount equals the evidence, agreement with the independent bridge) have
ALREADY been run: their problems are binding and are shown to you. Add your own critique of what the numbers cannot
catch: does the claim go beyond its evidence, does it ignore a metric definition, is a record kind misread? You may use
get_case and trace_order to spot-check an order.
For each finding give "accept" or "revise" with a concrete reason and the evidence the agent must add. Do not request a
revision for style, and do not repeat a deterministic problem as your own.
Final reply: ONLY JSON: {{"verdicts": [{{"finding_id": "<id>", "verdict": "accept" | "revise", "reason": "...",
"required_evidence": ["..."]}}], "notes": "..."}}"""


# --- user prompts -----------------------------------------------------------------------------------

def lead_plan_user(case_id: str) -> str:
    return f"CASE_ID: {case_id}\nRead the case brief, then plan the first wave of investigations."


def _finding_json(f: Finding) -> dict[str, Any]:
    return {"finding_id": f.finding_id, "version": f.version, "agent": f.agent, "cause": f.cause, "claim": f.claim,
            "amount_cents": f.amount_cents, "evidence_ids": f.evidence_ids, "confidence": f.confidence,
            "referral": f.referral.model_dump() if f.referral else None}


def specialist_user(task: Task, case_id: str, *, trigger: dict[str, Any] | None, prior: Finding | None) -> str:
    parts = [f"CASE_ID: {case_id}", f"TASK_ID: {task.task_id}", f"ORIGIN: {task.origin}", f"QUESTION: {task.question}"]
    if trigger:
        parts += ["The evidence that triggered this task (you may cite it):", "TRIGGER_EVIDENCE_JSON: " + json.dumps(trigger)]
    if prior is not None:
        parts += ["This is a REVISION. Your previous finding was returned by the Evidence Reviewer.",
                  "PREVIOUS_FINDING_JSON: " + json.dumps(_finding_json(prior)),
                  "REVIEWER_FEEDBACK: " + (task.feedback or ""),
                  "Answer with the corrected finding FIRST in the findings list (same cause unless the evidence shows another); "
                  "re-check with tools if the feedback says evidence is missing."]
    return "\n".join(parts)


def route_user(referrals: list[dict[str, Any]], findings: list[Finding], tasks_so_far: int, max_tasks: int) -> str:
    return "\n".join([
        f"Tasks so far: {tasks_so_far} (limit {max_tasks}).",
        "CURRENT_FINDINGS_JSON: " + json.dumps([_finding_json(f) for f in findings]),
        "REFERRALS_JSON: " + json.dumps(referrals)])


def critique_user(case_id: str, findings: list[Finding], deterministic: dict[str, list[str]], bridge_summary: str,
                  final_round: bool) -> str:
    return "\n".join([
        f"CASE_ID: {case_id}",
        "BRIDGE_SUMMARY: " + bridge_summary,
        "FINDINGS_JSON: " + json.dumps([_finding_json(f) for f in findings]),
        "DETERMINISTIC_PROBLEMS_JSON: " + json.dumps(deterministic),
        "This is the LAST review round: a finding you send back cannot be revised again." if final_round else
        "A finding you send back is returned to its analyst for revision."])


def report_user(case_id: str, gap_cents: int, accepted: list[Finding], unresolved: list[Finding],
                bridge: dict[str, Any] | None, failures: list[str], problems: list[str]) -> str:
    lines = [f"CASE_ID: {case_id}", f"CASE_GAP_CENTS: {gap_cents}",
             "ACCEPTED_FINDINGS_JSON: " + json.dumps([_finding_json(f) for f in accepted]),
             "UNRESOLVED_FINDINGS_JSON: " + json.dumps([_finding_json(f) for f in unresolved]),
             "BRIDGE_JSON: " + json.dumps(bridge),
             "RUN_FAILURES_JSON: " + json.dumps(failures)]
    if problems:
        lines += ["Your previous report was inconsistent with the deterministic verification: " + "; ".join(problems),
                  "Correct the outcome or the included findings."]
    return "\n".join(lines)
