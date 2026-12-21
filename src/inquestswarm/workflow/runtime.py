"""One agent task: a bounded tool-selection loop around the shared ModelGateway.

The model chooses which MCP tools to call and with which arguments; this runtime executes the calls
through the agent's role allowlist, feeds back compact results (a summary and a few sample rows, never
a full table) and finally parses the model's JSON answer. Every model request goes through the one
``ModelGateway`` and therefore through the shared ``CallBudget``.

Failure policy (the run degrades instead of dying):
- a tool that fails, is denied or gets malformed arguments is reported to the model and recorded;
- a malformed or unsupported final answer is sent back for at most ``max_repairs`` repair calls, then
  the task fails with ``AgentFailed``;
- ``BudgetExhausted`` and ``ModelCallFailed`` propagate to the caller untouched.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from inquestswarm.llm import ModelGateway
from inquestswarm.mcp_tools.client import ToolAccessDenied, ToolCallFailed
from inquestswarm.mcp_tools.evidence import Evidence
from inquestswarm.workflow.config import WorkflowConfig
from inquestswarm.workflow.review import CAUSE_CAPABILITY, OBSERVATIONS_FOR_CAUSE
from inquestswarm.workflow.state import Failure, Finding, StoredEvidence
from inquestswarm.workflow.trace import Emitter

M = TypeVar("M", bound=BaseModel)
Validator = Callable[[Any, set[str]], None]


class RoleTools(Protocol):
    def openai_tools(self) -> list[dict[str, Any]]: ...
    async def call(self, name: str, **arguments: Any) -> Evidence: ...


class AgentFailed(RuntimeError):
    """The agent could not produce a valid answer within its bounds."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


@dataclass
class RunRecord:
    """What a task produced on the way, kept even when the task later fails."""

    evidence: dict[str, StoredEvidence] = field(default_factory=dict)
    failures: list[Failure] = field(default_factory=list)


def extract_json(text: str) -> dict[str, Any]:
    """The first JSON object in a model reply (tolerates code fences and surrounding prose)."""
    start = text.find("{")
    if start < 0:
        raise ValueError("the reply contains no JSON object")
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as exc:
        raise ValueError(f"the reply is not valid JSON ({exc.msg})") from None
    if not isinstance(value, dict):
        raise ValueError("the reply must be a JSON object")
    return value


def _trim(value: Any) -> Any:
    return value[:300] + "…" if isinstance(value, str) and len(value) > 300 else value


def render_evidence(ev: Evidence, sample_rows: int) -> dict[str, Any]:
    """What a model gets to read: the summary, the totals and a few sample rows."""
    shown = [{"observation": r.observation, "record_id": r.record_id, "amount_cents": r.amount_cents,
              "related": r.related_record_ids[:4], "values": {k: _trim(v) for k, v in list(r.values.items())[:8]}}
             for r in ev.rows[:sample_rows]]
    out: dict[str, Any] = {"evidence_id": ev.evidence_id, "tool": ev.tool, "source": ev.source, "summary": ev.summary,
                           "amount_cents": ev.amount_cents, "row_count": ev.row_count, "sample_rows": shown}
    if ev.gap_cents is not None:
        out["gap_cents"] = ev.gap_cents
    if ev.residual_cents is not None:
        out["residual_cents"] = ev.residual_cents
    if ev.row_count > len(shown):
        out["omitted_rows"] = ev.row_count - len(shown)
    return out


MAX_CITED_EVIDENCE = 6  # distinct evidence objects shown to the reviewer per critique
MAX_CITED_CHARS = 12_000  # their total size as JSON (about 3,000 tokens)


def cited_evidence(findings: list[Finding], registry: dict[str, Evidence], *, max_rows: int, max_evidence: int = MAX_CITED_EVIDENCE,
                   max_chars: int = MAX_CITED_CHARS) -> tuple[list[dict[str, Any]], list[str]]:
    """The evidence the findings under review cite, rendered for the reviewer: only what is cited, bounded, relevant rows first.

    The reviewer judges whether a claim goes beyond its evidence, which it cannot do from an evidence ID and a tool name. It gets what the
    specialist got (``render_evidence``: summary, totals, sample rows with their values, e.g. the order and recognition dates) and is told
    how many rows it does not see (``omitted_rows``). Rows that can show the claimed cause come first, so a long bridge does not push
    them out. Returns the rendered evidence and the IDs that did not fit the bounds (the prompt names them, so nothing is silently dropped).
    """
    relevant: dict[str, set[str]] = {}  # evidence ID -> observations that can show the causes claimed on the strength of it
    for f in findings:
        for evidence_id in f.evidence_ids:
            if evidence_id in registry:
                relevant.setdefault(evidence_id, set()).update(OBSERVATIONS_FOR_CAUSE.get(f.cause or "", ()))
    shown: list[dict[str, Any]] = []
    not_shown: list[str] = []
    used = 0
    for evidence_id, observations in relevant.items():
        evidence = registry[evidence_id]
        ordered = evidence.model_copy(update={"rows": sorted(evidence.rows, key=lambda r: r.observation not in observations)})
        rows = max_rows
        rendered = render_evidence(ordered, rows)
        while rows > 1 and len(json.dumps(rendered)) > max_chars:  # one oversized evidence must not take the whole allowance
            rows -= 1
            rendered = render_evidence(ordered, rows)
        size = len(json.dumps(rendered))
        if len(shown) >= max_evidence or (shown and used + size > max_chars):
            not_shown.append(evidence_id)
            continue
        shown.append(rendered)
        used += size
    return shown, not_shown


def _describe(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, str):
        return repr(value[:40])
    return type(value).__name__ if isinstance(value, (list, dict)) else repr(value)


def problem_text(exc: Exception, known: set[str] | frozenset[str] = frozenset()) -> str:
    """What was wrong, where, what was sent instead, and, for evidence IDs, which values are valid.

    List positions are counted from 1 here, like the "finding 1" of the semantic checks, so the two kinds of
    feedback never disagree about which finding is meant.
    """
    if not isinstance(exc, ValidationError):
        return str(exc)
    parts = []
    for e in exc.errors()[:6]:
        path = ".".join(str(p + 1) if isinstance(p, int) else str(p) for p in e["loc"]) or "reply"
        got = "missing" if e["type"] == "missing" else _describe(e.get("input"))
        hint = ""
        if known and path.rsplit(".", 1)[-1] in ("evidence_id", "evidence_ids"):
            hint = f" Use evidence IDs you have seen: {', '.join(sorted(known))}."
            if path.endswith("referral.evidence_id"):
                hint += " If nothing you saw triggered the referral, set referral to null."
        parts.append(f"{path}: {e['msg']} (got {got}).{hint}")
    return " ".join(parts)


def specialist_validator(output: Any, known: set[str], *, allowed_causes: frozenset[str] | None = None,
                         prior: Finding | None = None, revising: bool = False,
                         binding: bool = False) -> None:
    """Semantic checks on a specialist's answer, with feedback that names the field, the value and a way out.

    - findings cite only evidence the agent has seen (checked per field: ``evidence_ids`` or ``referral.evidence_id``);
    - a cause claim has evidence and an amount, and only causes the role's tools can show (``allowed_causes``);
    - a revision either corrects its finding with something new, refers it, or withdraws it. When the rejection rested on a
      deterministic check (``binding``) it may not repeat the finding unchanged; after a purely qualitative objection it may stand by it.
    """
    seen = ", ".join(sorted(known)) or "none"
    for i, f in enumerate(output.findings, 1):
        unknown = [e for e in f.evidence_ids if e not in known]
        if unknown:
            raise ValueError(f"finding {i}: evidence_ids cites evidence you have not seen: {', '.join(unknown)}. "
                             f"Evidence IDs you have seen: {seen}")
        if f.referral is not None and f.referral.evidence_id not in known:
            raise ValueError(f"finding {i}: referral.evidence_id {f.referral.evidence_id!r} is not evidence you have seen. "
                             f"Use the ID of the evidence that made you refer, one of: {seen}; or set referral to null")
        if f.cause is not None and allowed_causes is not None and f.cause not in allowed_causes:
            kinds = ", ".join(sorted(OBSERVATIONS_FOR_CAUSE.get(f.cause, ()))) or "rows no tool produces"
            capability = CAUSE_CAPABILITY.get(f.cause)
            refer = f"refer it (capability {capability})" if capability else "refer it to the capability that can show it"
            raise ValueError(f"finding {i} claims {f.cause}, which needs rows observed as {kinds}; none of your tools can "
                             f"produce them. Instead set cause to null (abstain) and report only what you saw, or {refer} so "
                             f"that an agent with the right tools examines it, or withdraw it (leave it out)")
        if f.cause is not None and (f.amount_cents is None or not f.evidence_ids):
            raise ValueError(f"finding {i} claims {f.cause} without amount_cents and evidence_ids")
    if output.withdrawn:
        if not revising or prior is None:
            raise ValueError("nothing to withdraw: this is not a revision of one of your findings; leave the claim out")
        other = [w.finding_id for w in output.withdrawn if w.finding_id != prior.finding_id]
        if other:
            raise ValueError(f"you can only withdraw your previous finding {prior.finding_id}, not {', '.join(other)}")
    if revising and prior is not None:
        withdrew = any(w.finding_id == prior.finding_id for w in output.withdrawn)
        if not withdrew and not output.findings:
            raise ValueError(f"a revision must contain a corrected finding or withdraw the previous one ({prior.finding_id})")
        same = (prior.cause, prior.amount_cents, frozenset(prior.evidence_ids))
        if binding and not withdrew and prior.cause is not None and any(
                (f.cause, f.amount_cents, frozenset(f.evidence_ids)) == same for f in output.findings):
            raise ValueError(f"your revision repeats {prior.finding_id} unchanged (same cause, amount, evidence) although it was "
                             "rejected on a binding check. Do not defend it again: add new evidence and change it, or refer it "
                             "(cause null plus a referral), or withdraw it (withdrawn)")


class AgentRuntime:
    def __init__(self, gateway: ModelGateway, emitter: Emitter, config: WorkflowConfig) -> None:
        self.gateway = gateway
        self.emitter = emitter
        self.config = config

    async def run(self, *, agent: str, task_id: str, phase: str, system: str, user: str, schema: type[M],
                  record: RunRecord, role: RoleTools | None = None, tool_names: tuple[str, ...] = (),
                  validator: Validator | None = None, known_ids: frozenset[str] | set[str] = frozenset()) -> M:
        tools = [t for t in (role.openai_tools() if role else []) if t["function"]["name"] in tool_names]
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        repairs, step, forced = 0, 0, False
        max_tokens = self.config.max_tokens
        while True:
            step += 1
            last = step >= self.config.max_task_steps
            if last and tools and not forced:
                forced = True
                messages.append({"role": "user", "content":
                                 "No more tool calls are available. Reply now with the final JSON answer only."})
            offered = tools if tools and not last else None
            response = await self.gateway.acomplete(messages, component=f"{agent}:{phase}", tools=offered,
                                                    max_tokens=max_tokens)
            message = response.choices[0].message
            calls = list(message.tool_calls or [])
            if calls and offered and role is not None:
                messages.append({"role": "assistant", "content": message.content or "", "tool_calls": [
                    {"id": c.id, "type": "function", "function": {"name": c.function.name,
                                                                 "arguments": c.function.arguments}} for c in calls]})
                for i, call in enumerate(calls):
                    content = (await self.execute_tool(agent, task_id, role, call, record)
                               if i < self.config.max_tool_calls_per_reply
                               else json.dumps({"error": "too many tool calls in one reply; this one was skipped"}))
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
                continue
            text = message.content or ""
            try:
                output = schema.model_validate(extract_json(text))
                if validator is not None:
                    validator(output, set(known_ids) | set(record.evidence))
                return output
            except (ValueError, ValidationError) as exc:
                problem = problem_text(exc, set(known_ids) | set(record.evidence))
                repairs += 1
                finish = response.choices[0].finish_reason
                usage = response.usage
                reasoning = getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
                self.emitter.emit("output_invalid", agent=agent, task_id=task_id, phase=phase, repair=repairs,
                                  problem=problem[:300], finish_reason=finish, max_tokens=max_tokens,
                                  completion_tokens=usage.completion_tokens if usage else None,
                                  reasoning_tokens=reasoning, reply_chars=len(text), reply_tail=text[-160:])
                if repairs > self.config.max_repairs:
                    raise AgentFailed("malformed_output", f"no valid answer after {repairs - 1} repair(s): {problem[:200]}") from None
                if finish == "length":
                    # Cut off by the output limit: asking again at the same limit would most likely be cut off again,
                    # and the broken text is useless context. Retry with a larger limit and ask for a shorter answer.
                    max_tokens = min(max_tokens * 2, self.config.max_tokens_cap)
                    messages.append({"role": "user", "content":
                                     "Your previous reply was cut off by the output limit before the JSON was complete. "
                                     "Reply again with ONLY the complete JSON object, and keep it shorter: brief strings, "
                                     "no commentary."})
                else:
                    messages += [{"role": "assistant", "content": text or "(empty reply)"},
                                 {"role": "user", "content": f"Your reply was invalid: {problem}. "
                                                             "Reply again with ONLY the JSON object in the required format."}]

    async def execute_tool(self, agent: str, task_id: str, role: RoleTools, call: Any, record: RunRecord) -> str:
        name = call.function.name

        def fail(kind_event: str, reason: str) -> str:
            record.failures.append(Failure(kind="tool", agent=agent, task_id=task_id, detail=f"{name}: {reason}"))
            self.emitter.emit(kind_event, agent=agent, task_id=task_id, tool=name, reason=reason[:200])
            return json.dumps({"error": reason})

        try:
            arguments = json.loads(call.function.arguments or "{}")
            if not isinstance(arguments, dict):
                raise ValueError("arguments must be a JSON object")
        except ValueError:
            return fail("tool_failed", "the tool arguments are not a valid JSON object")
        self.emitter.emit("tool_selected", agent=agent, task_id=task_id, tool=name, args=arguments)
        try:
            evidence = await role.call(name, **arguments)
        except ToolAccessDenied:
            return fail("tool_denied", f"tool {name!r} is not available to your role")
        except ToolCallFailed as exc:
            return fail("tool_failed", exc.reason)
        except TypeError as exc:
            return fail("tool_failed", f"bad arguments: {exc}")
        record.evidence.setdefault(evidence.evidence_id, StoredEvidence(
            evidence=evidence, agent=agent, task_id=task_id, at=datetime.now(UTC).isoformat(timespec="milliseconds")))
        self.emitter.emit("tool_result", agent=agent, task_id=task_id, tool=name, evidence_id=evidence.evidence_id,
                          rows=evidence.row_count, amount_cents=evidence.amount_cents)
        return json.dumps(render_evidence(evidence, self.config.sample_rows))
