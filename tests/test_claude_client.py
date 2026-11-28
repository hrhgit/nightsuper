import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from anthropic.types.beta import BetaUsage

from nightsuper.llm import BudgetReached, Claude, FALLBACK_BETA, ModelResult, ToolCall
from nightsuper.planner import TOOL_SPECS, plan


@pytest.mark.parametrize(("model_id", "fallback"), [
    ("claude-opus-5-5", {"betas": [FALLBACK_BETA], "fallbacks": "default"}),
    ("claude-haiku-5-5", {}),
])
async def test_sdk_request_cost_and_budget_stop(monkeypatch, model_id, fallback):
    monkeypatch.setenv("READER_MODEL", model_id)
    monkeypatch.setenv("PLANNER_MODEL", "claude-opus-5-5")
    monkeypatch.setenv("RUN_BUDGET_USD", "2.25")
    observed = asyncio.current_task()
    record = Mock()
    model = Claude("test-placeholder", record)
    usage = BetaUsage(input_tokens=1000, output_tokens=100)
    response = SimpleNamespace(usage=usage, model=model_id, stop_reason="end_turn", content=[])

    async def create(**params):
        assert asyncio.current_task() is not observed
        assert params == dict(model=model_id, max_tokens=8000, system="Read",
                              messages=[{"role": "user", "content": "Input"}],
                              output_config={"effort": "low"}, **fallback)
        return response

    try:
        with monkeypatch.context() as patch:
            patch.setattr(model.client.beta.messages, "create", AsyncMock(side_effect=create))
            await model.request("reader", system="Read", content="Input", max_tokens=8000, effort="low")
            model.budget.run_cap = model.cost
            with pytest.raises(BudgetReached):
                await model.request("reader", system="Read", content="Input", max_tokens=8000, effort="low")
            assert model.client.beta.messages.create.await_count == 1
        assert model.cost == Decimal("0.006" if fallback else "0.00015")
        assert model.calls == 1
        assert [call.args[0] for call in record.call_args_list] == ["model_request", "model_usage", "budget_denied"]
    finally:
        await model.client.close()


async def test_planner_uses_strict_tools_and_retries_no_tool_once():
    response = ModelResult()
    proposal = ModelResult(calls=(ToolCall("close_work_order",
                                           {"work_order": "test", "reason": "Complete."}),))
    model = SimpleNamespace(request=AsyncMock(side_effect=[response, proposal]))
    result = await plan(model, {"work_order": "test"})
    assert result.name == "close_work_order"
    assert model.request.await_count == 2
    args, params = model.request.call_args
    assert args == ("planner",)
    assert params["effort"] == "medium"
    assert "exactly one tool" in params["system"]
    assert params["max_tokens"] == 16000 and "thinking" not in params
    assert len(TOOL_SPECS) == 9
    assert any(tool["name"] == "resolve_duplicate" for tool in TOOL_SPECS)
    for tool in TOOL_SPECS:
        assert tool["strict"] and tool["input_schema"]["additionalProperties"] is False


def test_r7_reserves_budget_for_each_order_and_for_the_run():
    from nightsuper.budget import BudgetLedger

    ledger = BudgetLedger(Decimal("3.00"), Decimal("2.25"))
    ledger.reserve(Decimal("2.00"), "one")
    ledger.add(Decimal("2.00"), "one")
    with pytest.raises(BudgetReached) as order:
        ledger.reserve(Decimal("0.30"), "one")
    assert order.value.order_id == "one"
    ledger.reserve(Decimal("0.30"), "two")
    ledger.add(Decimal("0.30"), "two")
    with pytest.raises(BudgetReached) as run:
        ledger.reserve(Decimal("0.80"), "two")
    assert run.value.order_id is None and ledger.total == Decimal("2.30")
