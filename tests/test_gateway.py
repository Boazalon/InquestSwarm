import asyncio
import logging

import httpx
import pytest
from conftest import FAKE_KEY, completion, error
from model_fakes import say

from inquestswarm.llm import BudgetExhausted, CallBudget, ModelCallFailed, ModelGateway

MESSAGES = [{"role": "user", "content": "ping"}]


def make_gateway(provider, budget, **kwargs):
    return ModelGateway(
        budget,
        model="fake/model",
        api_key=FAKE_KEY,
        base_url="http://fake-provider.test/v1",
        http_client=provider.sync_client(),
        async_http_client=provider.async_client(),
        sleep=lambda _s: None,
        backoff_s=0,
        **kwargs,
    )


def test_success_counts_one_attempt(fake_provider):
    provider = fake_provider(lambda body, n: completion("pong"))
    budget = CallBudget(5)
    resp = make_gateway(provider, budget).complete(MESSAGES, component="test")
    assert resp.choices[0].message.content == "pong"
    assert provider.count == budget.used == 1
    assert provider.bodies[0]["max_tokens"] == 512


def test_transient_error_retry_is_counted(fake_provider):
    provider = fake_provider(lambda body, n: error(500) if n == 1 else completion("ok"))
    budget = CallBudget(5)
    make_gateway(provider, budget, max_attempts=2).complete(MESSAGES, component="test")
    assert provider.count == budget.used == 2


def test_timeout_is_retried_and_counted(fake_provider):
    def responder(body, n):
        if n == 1:
            return httpx.ReadTimeout("fake timeout")
        return completion("ok")

    provider = fake_provider(responder)
    budget = CallBudget(5)
    make_gateway(provider, budget, max_attempts=2).complete(MESSAGES, component="test")
    assert provider.count == budget.used == 2


def test_sdk_internal_retries_are_disabled(fake_provider):
    # With the SDK default (max_retries=2) one 500 would produce 3 hidden requests.
    provider = fake_provider(lambda body, n: error(500))
    budget = CallBudget(5)
    with pytest.raises(ModelCallFailed) as exc:
        make_gateway(provider, budget, max_attempts=1).complete(MESSAGES, component="test")
    assert provider.count == budget.used == 1
    assert exc.value.attempts == 1 and exc.value.provider_status == 500


def test_persistent_rate_limit_stops_after_max_attempts_without_chained_cause(fake_provider):
    provider = fake_provider(lambda body, n: error(429))
    budget = CallBudget(10)
    with pytest.raises(ModelCallFailed) as exc:
        make_gateway(provider, budget, max_attempts=3).complete(MESSAGES, component="test")
    assert provider.count == budget.used == 3
    assert exc.value.__cause__ is None and exc.value.__context__ is None
    assert "rate limit" not in str(exc.value).lower()


def test_non_retryable_client_error_is_not_retried(fake_provider):
    provider = fake_provider(lambda body, n: error(400))
    budget = CallBudget(5)
    with pytest.raises(ModelCallFailed):
        make_gateway(provider, budget, max_attempts=3).complete(MESSAGES, component="test")
    assert provider.count == budget.used == 1


def test_budget_exhaustion_blocks_retry_before_any_request(fake_provider):
    provider = fake_provider(lambda body, n: error(500))
    budget = CallBudget(1)
    with pytest.raises(BudgetExhausted):
        make_gateway(provider, budget, max_attempts=3).complete(MESSAGES, component="test")
    assert provider.count == budget.used == 1  # second attempt denied, never sent


def test_async_path_counts_retries(fake_provider):
    provider = fake_provider(lambda body, n: error(503) if n == 1 else completion("ok"))
    budget = CallBudget(5)
    gateway = make_gateway(provider, budget, max_attempts=2)
    resp = asyncio.run(gateway.acomplete(MESSAGES, component="test"))
    assert resp.choices[0].message.content == "ok"
    assert provider.count == budget.used == 2


def test_concurrent_async_calls_share_one_budget(fake_provider):
    provider = fake_provider(lambda body, n: completion("ok"))
    budget = CallBudget(4)
    gateway = make_gateway(provider, budget)

    async def main():
        return await asyncio.gather(
            *[gateway.acomplete(MESSAGES, component=f"agent{i}") for i in range(6)],
            return_exceptions=True,
        )

    results = asyncio.run(main())
    assert sum(isinstance(r, BudgetExhausted) for r in results) == 2
    assert provider.count == budget.used == 4


# --- usage and finish reason ----------------------------------------------------------------------

def test_usage_is_aggregated_per_component_with_reasoning_and_truncation(fake_provider):
    replies = {1: say("a", usage=(100, 40, 25)), 2: say('{"cut": "of', finish="length", usage=(200, 700, 650)),
               3: say("c", usage=(50, 10, None))}
    provider = fake_provider(lambda body, n: replies[n])
    gateway = make_gateway(provider, CallBudget(10))
    gateway.complete(MESSAGES, component="finance_analyst:investigate")
    gateway.complete(MESSAGES, component="evidence_reviewer:critique")
    asyncio.run(gateway.acomplete(MESSAGES, component="finance_analyst:investigate"))
    total = gateway.usage.total
    assert (total.calls, total.prompt_tokens, total.completion_tokens, total.total_tokens) == (3, 350, 750, 1100)
    assert total.reasoning_tokens == 675 and total.truncated_replies == 1 and total.model_seconds > 0
    by = gateway.usage.by_agent()
    assert set(by) == {"finance_analyst", "evidence_reviewer"} and by["finance_analyst"].calls == 2
    assert by["evidence_reviewer"].truncated_replies == 1 and by["evidence_reviewer"].completion_tokens == 700


def test_failed_attempts_add_no_usage_and_the_call_log_carries_finish_reason_and_token_split(fake_provider, caplog):
    caplog.set_level(logging.INFO, logger="inquestswarm.llm.gateway")
    provider = fake_provider(lambda body, n: error(500) if n == 1 else say("ok", finish="length", usage=(120, 80, 60)))
    gateway = make_gateway(provider, CallBudget(5, run_id="u1"), max_attempts=2)
    gateway.complete(MESSAGES, component="lead_investigator:plan")
    assert gateway.usage.total.calls == 1 and gateway.usage.total.total_tokens == 200
    line = next(r.getMessage() for r in caplog.records if "model call ok" in r.getMessage())
    for field in ("run_id=u1", "finish_reason=length", "prompt_tokens=120", "completion_tokens=80", "reasoning_tokens=60"):
        assert field in line, field
