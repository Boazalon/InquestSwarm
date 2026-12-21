"""Plain-text rendering of progress events and of the final investigation report (no ground truth here)."""

from __future__ import annotations

from typing import Any

from inquestswarm.workflow.graph import InvestigationResult
from inquestswarm.workflow.trace import TraceEvent


def cents(value: int | None) -> str:
    if value is None:
        return "-"
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value) // 100:,}.{abs(value) % 100:02d}"


def _args(args: dict[str, Any]) -> str:
    return ", ".join(f"{k}={v}" for k, v in args.items())


def format_event(e: TraceEvent) -> str | None:
    """One progress line per notable event, or None for events that are only kept in the trace."""
    d, who = e.detail, f"{e.agent:<17}"
    head = f"[{e.t:6.1f}s] {who}"
    text = {
        "run_start": f"run started for {d.get('case_id')} (model {d.get('model')}, budget {d.get('budget_limit')} calls)",
        "plan_ready": f"plan ready; hypotheses: {'; '.join(d.get('hypotheses') or [])}",
        "plan_fallback": f"PLAN FALLBACK: could not plan, using the case's source analysts {d.get('agents')}",
        "bootstrap_case": "read the case brief on the lead's behalf",
        "required_delegation": f"the Lead left out the verification you asked for; delegating it to {d.get('to')} by rule",
        "source_verification": f"source verification {'performed' if d.get('performed') else 'NOT PERFORMED'}: {d.get('detail')}",
        "delegation": (f"delegates {e.task_id} to {d.get('to')} ({d.get('origin')})"
                       + (f" because of {d.get('referral')}: needs '{d.get('capability')}', evidence {d.get('trigger_evidence')}"
                          if d.get("referral") else f": {str(d.get('question'))[:90]}")),
        "task_start": f"{e.task_id} started ({d.get('origin')}, wave {d.get('wave')})",
        "task_end": f"{e.task_id} {d.get('outcome')} after {d.get('duration_s')}s",
        "task_failed": f"{e.task_id} FAILED: {d.get('reason')}",
        "tool_selected": f"chose tool {d.get('tool')}({_args(d.get('args', {}))})",
        "tool_result": f"{d.get('tool')} -> {d.get('rows')} row(s), {cents(d.get('amount_cents'))}, {d.get('evidence_id')}",
        "tool_failed": f"TOOL FAILED {d.get('tool')}: {d.get('reason')}",
        "tool_denied": f"TOOL DENIED {d.get('tool')}: {d.get('reason')}",
        "output_invalid": (f"reply invalid (repair {d.get('repair')}, finish_reason={d.get('finish_reason')}, "
                           f"{d.get('completion_tokens')} completion tokens of limit {d.get('max_tokens')}): {d.get('problem')}"),
        "finding": (f"finding {d.get('finding')} v{d.get('version')}: {d.get('cause') or 'no cause'} "
                    f"{cents(d.get('amount_cents'))}" + (f", refers to '{d.get('referral')}'" if d.get("referral") else "")),
        "referral_raised": f"referral {d.get('referral')}: needs '{d.get('capability')}' ({d.get('reason')})",
        "referral_lookup": f"registry lookup '{d.get('capability')}' -> {d.get('candidates') or 'no agent'}",
        "referral_unresolved": f"referral {d.get('referral')} UNRESOLVED: no agent has '{d.get('capability')}'",
        "referral_dismissed": f"referral {d.get('referral')} dismissed: {d.get('reason')}",
        "referral_duplicate": f"referral {d.get('referral')} NOT repeated: {d.get('duplicate_of')} already asked '{d.get('capability')}' "
                              f"about {d.get('trigger_evidence')}",
        "referral_skipped": f"referral {d.get('referral')} skipped ({d.get('reason')})",
        "route_fallback": f"ROUTE FALLBACK: {d.get('reason')}",
        "dismissal_overruled": f"dismissal of {d.get('referral')} OVERRULED, delegating instead: {d.get('why')}",
        "finding_withdrawn": f"{d.get('finding')} v{d.get('version')} WITHDRAWN: {d.get('reason')}",
        "controlled_flaw": f"CONTROLLED FLAW injected into {d.get('finding')}: {d.get('note')}",
        "finding_accepted": (f"accepted {d.get('finding')} v{d.get('version')}"
                             + (f" as an observation, reservation: {d.get('reservation')}" if d.get("reservation") else "")),
        "revision_requested": (f"REVISE {d.get('finding')} v{d.get('version')} -> {d.get('to')}"
                               f"{' [controlled flaw]' if d.get('controlled_flaw') else ''}: {d.get('feedback')}"),
        "finding_unresolved": f"{d.get('finding')} unresolved after the revision limit: {d.get('reason')}",
        "coverage_gap": f"coverage gap: bridge attributes {cents(d.get('amount_cents'))} to {d.get('observation')}, "
                        f"no finding claims {d.get('cause')}",
        "report_rejected": f"report attempt {d.get('attempt')} rejected by verification: {d.get('problems')}",
        "outcome_corrected": f"OUTCOME CORRECTED: {d.get('reason')}",
        "report_fallback": f"REPORT FALLBACK: {d.get('reason')}",
        "report_ready": f"report ready: {d.get('outcome')}, unexplained {cents(d.get('unexplained_cents'))}",
        "budget_exhausted": f"BUDGET EXHAUSTED ({d.get('used')}/{d.get('limit')} calls): stopping",
        "run_end": f"run finished: {d.get('status')}, {d.get('model_calls')} model call(s), "
                   f"{d.get('total_tokens')} tokens, {d.get('elapsed_s')}s",
    }.get(e.kind)
    return None if text is None else head + " " + text


def render_report(r: InvestigationResult) -> str:
    out: list[str] = ["", "=" * 78, f"INVESTIGATION REPORT   run {r.run_id}   case {r.case_id}   status: {r.status.upper()}", "=" * 78]
    if r.answer is None:
        out += ["No conclusion was reached.", r.narrative]
    else:
        a = r.answer
        out += [f"Outcome: {a['outcome']}   gap A-B: {cents(a['gap_cents'])}   unexplained: {cents(a['unexplained_cents'])}"]
        for c in a["causes"]:
            out.append(f"  - {c['cause']}: {cents(c['amount_cents'])}   evidence {', '.join(c['evidence_ids'])}")
        out += [f"Case/bridge evidence: {', '.join(a['evidence_ids'])}", "", r.narrative]
    for text in r.limitations:
        out.append(f"Limitation: {text}")
    for text in r.verification:
        out.append(f"VERIFICATION PROBLEM: {text}")

    if (check := r.source_verification) is not None:
        out += ["", "Source verification (requested by you)",
                f"  {'PERFORMED' if check.performed else 'NOT PERFORMED'}: {check.detail}"]
        out += [f"  {finding} {claim}" for finding, claim in zip(check.finding_ids, check.claims)]
        if check.evidence_ids:
            out.append(f"  order evidence: {', '.join(check.evidence_ids)}")

    out += ["", "Agents and concurrency"]
    for t in r.timings:
        out.append(f"  {t.task_id:<4} {t.agent:<17} wave {t.wave}  {t.start_s:6.2f}s -> {t.end_s:6.2f}s "
                   f"({t.duration_s:.2f}s)  {t.outcome}")
    for w in r.concurrency:
        if len(w.tasks) > 1:
            out.append(f"  wave {w.wave}: {', '.join(w.tasks)} ran {'CONCURRENTLY' if w.overlapped else 'sequentially'}; "
                       f"wall time {w.wall_s:.2f}s vs {w.sum_s:.2f}s sum of task durations")

    out += ["", "Delegation (discovery)"]
    delegations = [e for e in r.trace if e.kind == "delegation"]
    for e in delegations:
        why = (f"referral {e.detail['referral']} ({e.detail.get('capability')}) triggered by {e.detail.get('trigger_evidence')}"
               if e.detail.get("referral") else "initial plan")
        out.append(f"  {e.task_id:<4} -> {e.detail['to']:<17} {why}")

    out += ["", "Findings and review"]
    for f in r.findings:
        flag = ("  [CONTROLLED FLAW]" if f.controlled_flaw else "") + ("  [WITHDRAWN]" if f.withdrawn else "")
        out.append(f"  {f.finding_id} v{f.version} {f.agent}: {f.cause or 'no cause'} {cents(f.amount_cents)}{flag}")
    for review in r.reviews:
        for v in review.verdicts:
            out.append(f"  review {review.round}: {v.finding_id} v{v.version} -> {v.verdict}"
                       + (f" ({v.reason[:110]})" if v.verdict == "revise" else ""))
    out.append(f"  revision rounds used: {r.revision_rounds}")

    if r.failures:
        out += ["", "Failures"] + [f"  {f.kind}: {f.agent} {f.task_id} {f.detail}" for f in r.failures]
    u = r.usage
    out += ["", f"Model calls: {r.budget_used}/{r.budget_limit} (denied: {r.budget_denied}); replies cut off by the output limit: "
                f"{u.truncated_replies}",
            f"Tokens: prompt {u.prompt_tokens}, completion {u.completion_tokens} (reasoning {u.reasoning_tokens}), "
            f"total {u.total_tokens}",
            f"Elapsed: {r.elapsed_s:.1f}s wall; model time {u.model_seconds:.1f}s summed over calls (calls overlap)",
            "Tokens by agent:"]
    for agent, a in r.usage_by_agent.items():
        out.append(f"  {agent:<18} {a.calls:>2} calls  {a.total_tokens:>6} tokens  {a.model_seconds:6.1f}s"
                   + (f"  {a.truncated_replies} cut off" if a.truncated_replies else ""))
    if r.controlled_flaw:
        out.append("NOTE: this run contains a CONTROLLED FLAW (a deliberately wrong intermediate result, see above).")
    return "\n".join(out)
