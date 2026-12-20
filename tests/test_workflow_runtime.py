"""Agent runtime: tool-selection loop, repair of malformed output, tool failures, bounds, budget.

Level: integration of the runtime with the real ModelGateway/CallBudget over a fake HTTP provider;
the MCP toolbox is a small stub here (the real stdio server is exercised in test_workflow_e2e.py).
"""

from __future__ import annotations

import json

import pytest
from conftest import FAKE_KEY
from model_fakes import call_tools, say, say_json

from inquestswarm.llm import BudgetExhausted, CallBudget, ModelGateway
from inquestswarm.mcp_tools.client import ToolAccessDenied, ToolCallFailed
from inquestswarm.mcp_tools.evidence import EvidenceRow, make_evidence
from inquestswarm.workflow.config import WorkflowConfig
from inquestswarm.workflow.registry import AgentRegistry
from inquestswarm.workflow.runtime import AgentFailed, AgentRuntime, RunRecord, extract_json, specialist_validator
from inquestswarm.workflow.state import SpecialistOutput
from inquestswarm.workflow.trace import Emitter

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


ROWS = [EvidenceRow(observation="recognition_shift", record_id=f"ORD-{i}", order_id=f"ORD-{i}", amount_cents=10,
                    values={"note": "x" * 600}) for i in range(30)]
EV = make_evidence(tool="ledger_recognition_shifts", source="finance", tables=["ledger_entries"],
                   args={"case_id": "INV-1001"}, summary="30 shifted", rows=ROWS)


class StubRole:
    """The part of RoleToolbox the runtime uses."""

    def __init__(self, results, allowed=None):
        self.results, self.allowed, self.calls = results, allowed or set(results), []

    def openai_tools(self):
        return [{"type": "function", "function": {"name": n, "description": n, "parameters": {"type": "object"}}}
                for n in sorted(self.allowed)]

    async def call(self, name, **arguments):
        self.calls.append((name, arguments))
        if name not in self.allowed:
            raise ToolAccessDenied(f"role may not use {name}")
        result = self.results[name]
        if isinstance(result, Exception):
            raise result
        return result


def build(fake_provider, responder, *, limit=20, config=None):
    provider = fake_provider(responder)
    budget = CallBudget(limit, run_id="rt")
    gateway = ModelGateway(budget, model="fake/model", api_key=FAKE_KEY, base_url="http://fake.test/v1",
                           http_client=provider.sync_client(), async_http_client=provider.async_client(),
                           sleep=lambda _s: None, backoff_s=0)
    runtime = AgentRuntime(gateway, Emitter("rt"), config or WorkflowConfig())
    return runtime, provider, budget


def ask(runtime, role, record, *, validator=None, tool_names=("ledger_recognition_shifts",)):
    return runtime.run(agent="finance_analyst", task_id="T1", phase="investigate", system="sys", user="usr",
                       schema=SpecialistOutput, validator=validator, role=role, tool_names=tool_names, record=record)


def finding_json(evidence_id, **extra):
    return {"summary": "s", "findings": [{"cause": "timing_cutoff", "claim": "c", "amount_cents": 300,
                                          "evidence_ids": [evidence_id], **extra}]}


def test_extract_json_handles_fences_prose_and_garbage():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('Sure! {"a": {"b": 2}} done') == {"a": {"b": 2}}
    for bad in ("no json here", "[1, 2]", '{"a": '):
        with pytest.raises(ValueError):
            extract_json(bad)


async def test_model_selects_a_tool_and_cites_its_evidence(fake_provider):
    def responder(body, n):
        if n == 1:
            return call_tools(("ledger_recognition_shifts", {"case_id": "INV-1001"}))
        return say_json(finding_json(EV.evidence_id))

    runtime, provider, budget = build(fake_provider, responder)
    role, record = StubRole({"ledger_recognition_shifts": EV}), RunRecord()
    out = await ask(runtime, role, record)
    assert role.calls == [("ledger_recognition_shifts", {"case_id": "INV-1001"})]
    assert out.findings[0].evidence_ids == [EV.evidence_id] and EV.evidence_id in record.evidence
    assert record.evidence[EV.evidence_id].agent == "finance_analyst" and record.evidence[EV.evidence_id].task_id == "T1"
    assert provider.count == budget.used == 2
    first_tools = [t["function"]["name"] for t in provider.bodies[0]["tools"]]
    assert first_tools == ["ledger_recognition_shifts"]


async def test_a_model_sees_a_bounded_sample_never_the_full_table(fake_provider):
    def responder(body, n):
        return call_tools(("ledger_recognition_shifts", {})) if n == 1 else say_json(finding_json(EV.evidence_id))

    runtime, provider, _ = build(fake_provider, responder, config=WorkflowConfig(sample_rows=3))
    await ask(runtime, StubRole({"ledger_recognition_shifts": EV}), RunRecord())
    tool_message = next(m for m in provider.bodies[1]["messages"] if m["role"] == "tool")
    shown = json.loads(tool_message["content"])
    assert len(shown["sample_rows"]) == 3 and shown["row_count"] == 30 and shown["omitted_rows"] == 27
    assert shown["evidence_id"] == EV.evidence_id and len(tool_message["content"]) < 3_000


async def test_malformed_final_answer_is_repaired_once_and_counted(fake_provider):
    def responder(body, n):
        return say("I think it was timing") if n == 1 else say_json({"summary": "ok", "findings": []})

    runtime, provider, budget = build(fake_provider, responder)
    out = await ask(runtime, None, RunRecord(), tool_names=())
    assert out.summary == "ok" and provider.count == budget.used == 2
    assert "invalid" in provider.bodies[1]["messages"][-1]["content"].lower()


async def test_output_that_stays_malformed_fails_the_task_cleanly(fake_provider):
    runtime, provider, budget = build(fake_provider, lambda body, n: say('{"findings": [{"cause": "gremlins"}]}'))
    with pytest.raises(AgentFailed):
        await ask(runtime, None, RunRecord(), tool_names=())
    assert provider.count == budget.used == 2  # original + exactly one repair


async def test_citing_evidence_that_was_never_seen_is_sent_back_for_repair(fake_provider):
    def responder(body, n):
        return say_json(finding_json("EV-invented")) if n == 1 else say_json({"summary": "fixed", "findings": []})

    runtime, provider, _ = build(fake_provider, responder)
    out = await ask(runtime, None, RunRecord(), tool_names=(), validator=specialist_validator)
    assert out.summary == "fixed" and "EV-invented" in provider.bodies[1]["messages"][-1]["content"]


async def test_a_failing_tool_is_reported_to_the_model_and_recorded(fake_provider):
    def responder(body, n):
        if n == 1:
            return call_tools(("ledger_recognition_shifts", {"case_id": "INV-1001"}))
        return say_json({"summary": "tool unavailable", "findings": [], "unavailable": ["ledger_recognition_shifts"]})

    runtime, provider, _ = build(fake_provider, responder)
    record = RunRecord()
    out = await ask(runtime, StubRole({"ledger_recognition_shifts": ToolCallFailed("ledger_recognition_shifts", "boom")}), record)
    assert out.unavailable == ["ledger_recognition_shifts"]
    assert [(f.kind, f.agent) for f in record.failures] == [("tool", "finance_analyst")]
    assert "boom" in next(m for m in provider.bodies[1]["messages"] if m["role"] == "tool")["content"]


async def test_a_tool_outside_the_allowlist_and_bad_arguments_are_fed_back_not_fatal(fake_provider):
    def responder(body, n):
        if n == 1:
            return call_tools(("compute_bridge", {"case_id": "INV-1001"}))
        if n == 2:
            return call_tools(("ledger_recognition_shifts", "{not json"))
        return say_json({"summary": "gave up", "findings": []})

    runtime, provider, _ = build(fake_provider, responder)
    role = StubRole({"ledger_recognition_shifts": EV, "compute_bridge": EV}, allowed={"ledger_recognition_shifts"})
    record = RunRecord()
    await ask(runtime, role, record)
    assert [n for n, _ in role.calls] == ["compute_bridge"]  # bad JSON arguments never reached the toolbox
    assert len(record.failures) == 2


async def test_tool_calls_are_limited_per_task_then_a_final_answer_is_forced(fake_provider):
    def responder(body, n):
        if body.get("tools"):
            return call_tools(("ledger_recognition_shifts", {"case_id": "INV-1001"}))
        return say_json(finding_json(EV.evidence_id))

    runtime, provider, budget = build(fake_provider, responder, config=WorkflowConfig(max_task_steps=3))
    out = await ask(runtime, StubRole({"ledger_recognition_shifts": EV}), RunRecord())
    assert out.findings and provider.count == budget.used == 3
    assert "tools" not in provider.bodies[-1]  # the last call is the forced final answer


async def test_budget_exhaustion_stops_the_agent_without_a_request(fake_provider):
    runtime, provider, budget = build(fake_provider, lambda body, n: call_tools(("ledger_recognition_shifts", {})), limit=1)
    with pytest.raises(BudgetExhausted):
        await ask(runtime, StubRole({"ledger_recognition_shifts": EV}), RunRecord())
    assert provider.count == budget.used == 1 and budget.denied == 1


def test_registry_resolves_capabilities_at_runtime():
    registry = AgentRegistry()
    assert [c.role for c in registry.lookup("revenue_recognition_timing")] == ["finance_analyst"]
    assert [c.role for c in registry.lookup("etl_duplicate_loads")] == ["bi_analyst"]
    assert [c.role for c in registry.lookup("recognition timing")][:1] == ["finance_analyst"]  # no exact match
    assert registry.lookup("quantum_flux") == []
    assert "evidence_reviewer" not in {c.role for c in registry.delegable()}


# --- structured-output reliability: a reply cut off by the output limit ------------------------------

async def test_a_truncated_reply_is_retried_with_a_larger_output_limit_and_is_not_replayed(fake_provider):
    cut = '{"summary": "the unterminated'

    def responder(body, n):
        if n == 1:
            return say(cut, finish="length", usage=(300, 700, 640))
        return say_json({"summary": "ok", "findings": []})

    runtime, provider, budget = build(fake_provider, responder, config=WorkflowConfig(max_tokens=700))
    out = await ask(runtime, None, RunRecord(), tool_names=())
    assert out.summary == "ok" and provider.count == budget.used == 2
    assert provider.bodies[0]["max_tokens"] == 700 and provider.bodies[1]["max_tokens"] == 1400
    retry = provider.bodies[1]["messages"]
    assert all(cut not in (m["content"] or "") for m in retry)  # the broken text is not fed back
    assert "cut off" in retry[-1]["content"].lower() and "shorter" in retry[-1]["content"].lower()


async def test_the_larger_limit_is_capped(fake_provider):
    runtime, provider, _ = build(fake_provider, lambda body, n: say("{", finish="length"),
                                 config=WorkflowConfig(max_tokens=1500, max_tokens_cap=2048, max_repairs=2))
    with pytest.raises(AgentFailed):
        await ask(runtime, None, RunRecord(), tool_names=())
    assert [b["max_tokens"] for b in provider.bodies] == [1500, 2048, 2048]


async def test_an_invalid_reply_that_was_not_truncated_keeps_the_limit(fake_provider):
    runtime, provider, _ = build(fake_provider, lambda body, n: say("prose") if n == 1 else say_json({"summary": "x"}))
    await ask(runtime, None, RunRecord(), tool_names=())
    assert [b["max_tokens"] for b in provider.bodies] == [700, 700]


async def test_an_invalid_reply_is_logged_with_finish_reason_tokens_and_a_bounded_tail(fake_provider):
    def responder(body, n):
        return say("x" * 500 + 'tail"', finish="length", usage=(300, 700, 640)) if n == 1 else say_json({"summary": "x"})

    runtime, *_ = build(fake_provider, responder)
    await ask(runtime, None, RunRecord(), tool_names=())
    event = next(e for e in runtime.emitter.events if e.kind == "output_invalid")
    assert event.detail["finish_reason"] == "length" and event.detail["completion_tokens"] == 700
    assert event.detail["reasoning_tokens"] == 640 and event.detail["reply_chars"] == 505
    assert event.detail["reply_tail"].endswith('tail"') and len(event.detail["reply_tail"]) <= 160
