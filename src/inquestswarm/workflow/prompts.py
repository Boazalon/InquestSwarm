"""Distinct instructions, context and output contracts for the five agents.

Every system prompt starts with a ``[agent=<role> phase=<phase>]`` tag (cheap to log and to route in tests).
The prompts describe how to investigate in general; they contain no scenario knowledge and no expected answers.
User prompts carry machine-readable JSON blocks after a marker line, so a reply never depends on prose parsing.
"""

from __future__ import annotations

import json
from typing import Any

from inquestswarm.workflow.registry import AgentRegistry
from inquestswarm.workflow.review import CAUSE_CAPABILITY, observable_causes
from inquestswarm.workflow.state import Finding, Task

CONCISE = ("Be concise: at most 4 findings, every string at most 30 words, no commentary, no markdown, no text outside "
           "the single JSON object. Think briefly; a long deliberation can use up the output limit and cut the JSON off.")

CAUSE_LINES = {
    "timing_cutoff": "- timing_cutoff   : rows observed as recognition_shift (revenue recognized in a different month than ordered)",
    "refund_netting": "- refund_netting  : rows observed as refund_not_netted (a sales refund with no netted ledger entry)",
    "scope_filter": "- scope_filter    : rows observed as not_in_ledger (completed orders absent from the ledger; check is_test_order and\n"
                    "                    the metric definitions from get_case: a metric may count internal QA test orders)",
    "duplicate_load": "- duplicate_load  : rows observed as duplicate_rows (orders loaded more than once into BI)",
}
CLAIMABLE_ORDER = tuple(CAUSE_LINES)
ALL_CAUSES = (*CLAIMABLE_ORDER, "fx_conversion")


def causes_block(allowed: frozenset[str]) -> str:
    """The causes THIS role may claim: only those its own tools can show (the validator enforces the same set)."""
    mine = [c for c in CLAIMABLE_ORDER if c in allowed]
    others = [c for c in ALL_CAUSES if c not in allowed]
    if mine:
        text = ("Causes you may claim (closed list) and the evidence that can show each:\n"
                + "\n".join(CAUSE_LINES[c] for c in mine))
    else:
        text = ("You cannot claim any cause: your tools show records, not why they differ. Always answer with cause: null, "
                "say what the records show, and refer the question to the capability that can examine it.")
    text += ("\nA tool reports observations (facts about records). Turning them into a cause is YOUR inference; a cause "
             "without matching observation rows is an unsupported claim and will be rejected.")
    if mine and others:
        text += (f"\nYou cannot claim: {', '.join(others)} (no tool of yours shows them). For those use cause: null and a "
                 f"referral; capabilities: " + ", ".join(f"{c} -> {CAUSE_CAPABILITY[c]}" for c in others if c in CAUSE_CAPABILITY) + ".")
    text += ("\nRecords that are linked to no order (observation unlinked_entry) are not a cause: report them, do not invent one.")
    return text


SPECIALIST_FORMAT = """Work in this order: pick tools yourself (arguments are IDs only), read what they return, then answer.
Final reply: ONLY one JSON object, no prose:
{"summary": "<2 sentences>",
 "findings": [{"cause": "<one of the causes above, or null if your evidence does not establish one>",
               "claim": "<what you found, citing record kinds, not guesses>",
               "amount_cents": <integer: copy the amount_cents of the cited evidence; never compute it, or null>,
               "evidence_ids": ["EV-..."],
               "confidence": "low" | "medium" | "high",
               "referral": __REFERRAL_TYPE__{"capability": "<one capability from the registry>", "reason": "<why>",
                                   "evidence_id": "<the evidence that made you refer>"}}],
 "unavailable": ["<evidence you needed but could not get, e.g. a tool that failed>"],
 "withdrawn": []}
"withdrawn" is used only in a revision: [{"finding_id": "<your previous finding>", "reason": "<why you give it up>"}].
Rules: cite only evidence IDs you have seen; referral.evidence_id is one of them__NULL_REFERRAL__. Copy amounts; amounts are signed cents (gap = A - B). If a tool fails,
say so in "unavailable" and do not guess the cause. If your finding points at another system's data, add a referral
for the capability that can examine it instead of claiming a cause you cannot support. 
A claim rejected by a deterministic check is not defended by repeating it: correct it with new evidence, refer it, or withdraw it."""


def specialist_format(referral_required: bool = False) -> str:
    """The reply contract. ``referral_required``: the workflow demands a referral on every cause claim (the two-agent
    comparison, where another agent has to verify it), so a null referral is offered only for findings without a cause."""
    kind, null = (("(required when cause is not null; null only when cause is null) ", "; referral is null only when cause is null")
                  if referral_required else ("null | ", ", or referral is null"))
    return SPECIALIST_FORMAT.replace("__REFERRAL_TYPE__", kind).replace("__NULL_REFERRAL__", null)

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


def specialist_system(role: str, registry: AgentRegistry, *, referral_required: bool = False) -> str:
    capabilities = ", ".join(registry.capabilities())
    return (f"{tag(role, 'investigate')}\n{ROLE_BRIEF[role]}\n\n{causes_block(observable_causes(role))}\n\n{specialist_format(referral_required)}\n"
            f"Capabilities you may refer to: {capabilities}.\n{CONCISE}")


def lead_plan_system(registry: AgentRegistry) -> str:
    return f"""{tag('lead_investigator', 'plan')}
You are the Lead Investigator. You have NO direct access to the data: you read the case brief and delegate.
Registered agents:
{registry.describe()}

Plan the first wave. Read the case with get_case, form hypotheses (timing, refund treatment, scope or metric definition,
pipeline duplicates, unexplained records), then delegate at least TWO independent investigations to different delegable
agents, each with a focused question. Independent means they can run at the same time. Prefer the analysts of the two
systems the figures come from; add others only when a hypothesis needs them.
Final reply: ONLY JSON: {{"hypotheses": ["..."], "delegations": [{{"agent": "<role>", "question": "<focused question>"}}]}}
{CONCISE}"""


def lead_route_system(registry: AgentRegistry) -> str:
    return f"""{tag('lead_investigator', 'route')}
You are the Lead Investigator deciding what to do with REFERRALS: an agent found something outside its own domain, or the
reviewer found records that no finding covers. For each referral you receive the capability it needs, the reason, the
triggering evidence and the agents the registry resolved for that capability.
Delegate to one of the resolved candidates with a specific question that names the triggering evidence, or dismiss the
referral. A finding is a CLAIM until the reviewer has accepted it: you may dismiss a referral only when an ACCEPTED finding
(listed in VERIFIED_FINDING_IDS_JSON) already answers the same capability, and you must name it in "covered_by". A dismissal that
rests on an unreviewed finding is overruled by the system and the referral is delegated anyway, so delegate instead.
Delegate each referral at most once.
Registered agents:
{registry.describe()}
Final reply: ONLY JSON: {{"decisions": [{{"referral_id": "<id>", "action": "delegate" | "dismiss",
"agent": "<role or null>", "question": "<question or null>", "reason": "<why>", "covered_by": "<accepted finding id or null>"}}]}}
{CONCISE}"""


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
Final reply: ONLY JSON: {{"outcome": "...", "include_findings": ["T1.1"], "narrative": "...", "limitations": ["..."]}}
{CONCISE}"""


def reviewer_system() -> str:
    return f"""{tag('evidence_reviewer', 'critique')}
You are the Evidence Reviewer. You did not produce these findings and you do not investigate. Deterministic checks
(evidence exists, kind of evidence fits the cause, amount equals the evidence, agreement with the independent bridge) have
ALREADY been run: their problems are binding and are shown to you. Add your own critique of what the numbers cannot
catch: does the claim go beyond its evidence, does it ignore a metric definition, is a record kind misread? You may use
get_case and trace_order to spot-check an order.
CITED_EVIDENCE_JSON holds the rows the findings cite (bounded: omitted_rows says how many more exist). Judge each claim against
those rows: the order and recognition dates, record IDs and amounts are in each row's values. Do not ask for evidence that is
shown there. Ask for more only for what is really missing (another kind of record, the omitted rows, another system) and say so
in words; a claim the shown rows do not support is still a "revise".
For each finding give "accept" or "revise" with a concrete reason and the evidence the agent must add. Do not request a
revision for style, and do not repeat a deterministic problem as your own.
A finding whose cause is null is an observation, not a claim: it is never sent back for revision. Say in "reason" what it
does not show and it is recorded as a limitation. In "required_evidence" describe in words which tool or kind of record is
missing (for example "refund rows from ledger_refund_treatment"). Cite an evidence ID only if it is listed in
KNOWN_EVIDENCE_JSON; the ID of evidence that does not exist yet cannot be known, and a reply that names an invented ID is
rejected.
Final reply: ONLY JSON: {{"verdicts": [{{"finding_id": "<id>", "verdict": "accept" | "revise", "reason": "...",
"required_evidence": ["..."]}}], "notes": "..."}}
{CONCISE}"""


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
        repeat = ("Repeating the rejected finding unchanged is not allowed." if task.binding else
                  "(d) keep your previous finding unchanged, if your evidence supports it despite the objection (the objection "
                  "failed no deterministic check).")
        parts += ["This is a REVISION. Your previous finding was returned by the Evidence Reviewer.",
                  "PREVIOUS_FINDING_JSON: " + json.dumps(_finding_json(prior)),
                  "REVIEWER_FEEDBACK: " + (task.feedback or ""),
                  "Choose ONE: (a) a corrected finding FIRST in the findings list, supported by evidence you gather now with your "
                  "tools; (b) the same finding as cause null plus a referral, when another system's data is needed; "
                  "(c) withdraw it with withdrawn: [{finding_id, reason}] and findings: []. " + repeat]
    return "\n".join(parts)


def route_user(referrals: list[dict[str, Any]], findings: list[Finding], tasks_so_far: int, max_tasks: int,
               verified: list[str]) -> str:
    return "\n".join([
        f"Tasks so far: {tasks_so_far} (limit {max_tasks}).",
        "CURRENT_FINDINGS_JSON (claims; only the IDs in VERIFIED_FINDING_IDS_JSON are accepted by the reviewer): "
        + json.dumps([_finding_json(f) for f in findings]),
        "VERIFIED_FINDING_IDS_JSON: " + json.dumps(verified),
        "REFERRALS_JSON: " + json.dumps(referrals)])


def critique_user(case_id: str, findings: list[Finding], deterministic: dict[str, list[str]], bridge_summary: str,
                  final_round: bool, known_evidence: dict[str, str], cited: list[dict[str, Any]] | None = None,
                  not_shown: list[str] | None = None) -> str:
    lines = [
        f"CASE_ID: {case_id}",
        "BRIDGE_SUMMARY: " + bridge_summary,
        "KNOWN_EVIDENCE_JSON (the only evidence IDs that exist, with the tool that produced each): " + json.dumps(known_evidence),
        "FINDINGS_JSON: " + json.dumps([_finding_json(f) for f in findings]),
        "The rows each finding cites follow (bounded: omitted_rows counts the rows you do not see; the dates, record IDs and amounts "
        "of a row are in its values):",
        "CITED_EVIDENCE_JSON: " + json.dumps(cited or [])]
    if not_shown:
        lines.append("CITED_EVIDENCE_NOT_SHOWN_JSON (too much to show; spot-check with a tool if it matters): " + json.dumps(not_shown))
    return "\n".join([
        *lines,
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
