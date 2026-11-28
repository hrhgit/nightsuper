import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from anthropic.types.beta import BetaUsage

from nightsuper.llm import BudgetReached, Claude, FALLBACK_BETA
from nightsuper.planner import TOOL_SPECS, plan


@pytest.mark.parametrize(("model_id", "fallback"), [
    ("claude-opus-5-5", {"betas": [FALLBACK_BETA], "fallbacks": "default"}),
    ("claude-haiku-5-5", {}),
])
async def test_sdk_request_cost_and_budget_stop(monkeypatch, model_id, fallback):
    monkeypatch.setenv("READER_MODEL", model_id)
    monkeypatch.setenv("PLANNER_MODEL", "claude-opus-5-5")
    monkeypatch.setenv("RUN_BUDGET_USD", "0.0001")
    observed = asyncio.current_task()
    record = Mock()
    model = Claude("test-placeholder", record)
    usage = BetaUsage(input_tokens=1000, output_tokens=100)
    response = SimpleNamespace(usage=usage, model=model_id, stop_reason="end_turn")

    async def create(**params):
        assert asyncio.current_task() is not observed
        assert params == dict(model=model_id, max_tokens=8000, **fallback)
        return response

    try:
        with monkeypatch.context() as patch:
            patch.setattr(model.client.beta.messages, "create", AsyncMock(side_effect=create))
            with pytest.raises(BudgetReached):
                await model.request("reader", max_tokens=8000)
            with pytest.raises(BudgetReached):
                await model.request("reader", max_tokens=8000)
            assert model.client.beta.messages.create.await_count == 1
        assert model.cost == Decimal("0.006" if fallback else "0.00015")
        assert model.calls == 1
        assert record.call_args.args == ("model_usage",)
    finally:
        await model.client.close()


async def test_planner_uses_strict_tools_and_retries_no_tool_once():
    response = SimpleNamespace(stop_reason="end_turn", content=[])
    proposal = SimpleNamespace(stop_reason="tool_use", content=[
        SimpleNamespace(type="thinking"),
        SimpleNamespace(type="tool_use", name="close_work_order",
                        input={"work_order": "test", "reason": "Complete."}),
    ])
    model = SimpleNamespace(request=AsyncMock(side_effect=[response, proposal]))
    result = await plan(model, {"work_order": "test"})
    assert result.name == "close_work_order"
    assert model.request.await_count == 2
    args, params = model.request.call_args
    assert args == ("planner",)
    assert params["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert params["output_config"] == {"effort": "medium"}
    assert params["max_tokens"] == 16000 and "thinking" not in params
    assert len(TOOL_SPECS) == 8
    for tool in TOOL_SPECS:
        assert tool["strict"] and tool["input_schema"]["additionalProperties"] is False
