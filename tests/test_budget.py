import asyncio
import threading

import pytest

from inquestswarm.llm import BudgetExhausted, CallBudget


def test_reserves_until_limit_then_denies():
    budget = CallBudget(2)
    assert budget.reserve(component="a") == 1
    assert budget.reserve(component="a") == 2
    with pytest.raises(BudgetExhausted):
        budget.reserve(component="a")
    assert (budget.used, budget.remaining, budget.denied) == (2, 0, 1)


def test_zero_budget_denies_first_call():
    with pytest.raises(BudgetExhausted):
        CallBudget(0).reserve(component="a")


def test_negative_limit_rejected():
    with pytest.raises(ValueError):
        CallBudget(-1)


def test_exact_limit_under_thread_contention():
    budget = CallBudget(50)
    granted: list[int] = []
    lock = threading.Lock()
    start = threading.Barrier(16)

    def worker():
        start.wait()
        for _ in range(10):
            try:
                n = budget.reserve(component="thread")
            except BudgetExhausted:
                continue
            with lock:
                granted.append(n)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert budget.used == 50
    assert budget.denied == 16 * 10 - 50
    assert sorted(granted) == list(range(1, 51))  # every sequence number exactly once


def test_exact_limit_with_mixed_asyncio_and_worker_threads():
    budget = CallBudget(7)

    def try_reserve() -> bool:
        try:
            budget.reserve(component="mixed")
            return True
        except BudgetExhausted:
            return False

    async def on_loop() -> bool:
        await asyncio.sleep(0)
        return try_reserve()

    async def main() -> list[bool]:
        tasks = [asyncio.to_thread(try_reserve) for _ in range(15)] + [on_loop() for _ in range(15)]
        return await asyncio.gather(*tasks)

    results = asyncio.run(main())
    assert sum(results) == 7
    assert budget.used == 7 and budget.denied == 23
