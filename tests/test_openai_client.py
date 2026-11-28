import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from openai.types.responses import ResponseUsage

from nightsuper.llm import GPT, ModelError, strict_schema
from nightsuper.planner import plan
from nightsuper.reader import Reading, read
from test_reader import READING


def test_every_model_schema_is_strict():
    def walk(node):
        if isinstance(node, list):
            for child in node:
                walk(child)
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == node["properties"].keys()
            assert not any(item.get("type") == "null" for item in node.get("anyOf", []))
            for child in node.values():
                walk(child)

    schema = strict_schema(Reading)
    assert schema["properties"]["unit"]["type"] == ["string", "null"]
    assert "enum" not in schema["properties"]["unit"]  # read() adds the configured choices.
    walk(schema)


async def test_openai_responses_parameters_and_usage(monkeypatch):
    import json

    monkeypatch.setenv("READER_MODEL", "codex/gpt-6-luna")
    monkeypatch.setenv("PLANNER_MODEL", "codex/gpt-6.2-sol")
    usage = ResponseUsage(input_tokens=1000, input_tokens_details={"cached_tokens": 400, "cache_write_tokens": 0},
                          output_tokens=100, output_tokens_details={"reasoning_tokens": 80},
                          total_tokens=1100)
    reader = SimpleNamespace(status="completed", model="gpt-6-luna", usage=usage,
                             output=[], output_text=json.dumps(READING))
    planner = SimpleNamespace(status="completed", model="gpt-6.2-sol", usage=usage,
                              output_text="", output=[
        SimpleNamespace(type="reasoning"),
        SimpleNamespace(type="function_call", name="choose",
                        arguments='{"option_id":"first","reason":"Complete"}'),
    ])
    model = GPT("test-placeholder", Mock())
    create = AsyncMock(side_effect=[reader, planner])
    monkeypatch.setattr(model.client.responses, "create", create)
    try:
        assert (await read(model, "input", datetime.now(UTC))).unit == "2A"
        assert (await plan(model, {"options": [dict(option_id="first", arguments={})],
                                   "handles": []})).option_id == "first"
        first, second = (call.kwargs for call in create.await_args_list)
        assert first["model"] == "codex/gpt-6-luna"
        assert first["reasoning"] == {"effort": "low"}
        assert first["text"]["format"]["strict"] is True
        assert second["reasoning"] == {"effort": "medium"}
        assert second["tool_choice"] == "auto" and second["parallel_tool_calls"] is False
        assert all(tool["strict"] and tool["type"] == "function" for tool in second["tools"])
        for request in (first, second):
            assert request["store"] is False
            assert not ({"fallbacks", "betas", "thinking", "previous_response_id"} & request.keys())
        assert model.cost == Decimal("0.002354")
    finally:
        await model.client.close()


@pytest.mark.parametrize("status,parts,failure", [
    ("incomplete", [], "incomplete"),
    ("completed", [SimpleNamespace(type="refusal")], "refusal"),
])
async def test_openai_incomplete_or_refusal_fails_step(monkeypatch, status, parts, failure):
    monkeypatch.setenv("READER_MODEL", "gpt-6-luna")
    monkeypatch.setenv("PLANNER_MODEL", "gpt-6.2-sol")
    result = SimpleNamespace(status=status, model="gpt-6-luna", usage=None,
                             incomplete_details=SimpleNamespace(reason="max_output_tokens"),
                             output=[SimpleNamespace(type="message", content=parts)])
    model = GPT("test-placeholder", Mock())
    create = AsyncMock(return_value=result)
    monkeypatch.setattr(model.client.responses, "create", create)
    try:
        with pytest.raises(ModelError, match=failure):
            await read(model, "input", datetime.now(UTC))
        assert create.await_count == 1
    finally:
        await model.client.close()


@pytest.mark.integration
async def test_stop_cancels_openai_sdk_task(tmp_path, monkeypatch):
    import httpx
    from test_stop import close, setup_run, start, stop

    monkeypatch.setenv("READER_MODEL", "gpt-6-luna")
    monkeypatch.setenv("PLANNER_MODEL", "gpt-6.2-sol")
    runner = setup_run(tmp_path, object())
    model = GPT("test-placeholder", runner.audit)
    runner.model = model
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def slow(**params):
        assert asyncio.current_task().get_name() == "nightsuper:openai:safety_screen"
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(model.client.responses, "create", slow)
    try:
        task, port = await start(runner)
        await entered.wait()
        async with httpx.AsyncClient(trust_env=False) as control:
            result = await stop(control, port)
        assert await task == "stopped"
        assert cancelled.is_set()
        assert "nightsuper:openai:safety_screen" in result["cancelled"]
    finally:
        await model.client.close()
        close(runner)


@pytest.mark.parametrize("value", [None, "", "  "])
async def test_blank_base_url_resolves_official_endpoint(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("OPENAI_BASE_URL", value)
    monkeypatch.delenv("READER_MODEL", raising=False)
    monkeypatch.delenv("PLANNER_MODEL", raising=False)
    model = GPT("test-placeholder", Mock())
    try:
        assert str(model.client.base_url) == "https://api.openai.com/v1/"
        assert model.models == {"reader": "gpt-6-luna", "planner": "gpt-6.2-sol", "checks": "gpt-6-luna"}
    finally:
        await model.client.close()


def test_audit_hides_configured_key_and_endpoint(tmp_path, monkeypatch, capsys):
    from nightsuper.audit import Audit
    from nightsuper.storage import create_store
    from nightsuper.world import SimClock

    key = "example-only-test-key"
    endpoint = "http://gateway.test:9999/v1"
    monkeypatch.setenv("OPENAI_API_KEY", key)
    monkeypatch.setenv("OPENAI_BASE_URL", endpoint)
    db = create_store(tmp_path / "test.sqlite3")
    trace = tmp_path / "trace.jsonl"
    audit = Audit(db, SimClock(datetime.now(UTC)), trace, "test")
    try:
        audit("model_error", note=f"Test {key} at {endpoint}")
        for output in (capsys.readouterr().out, trace.read_text()):
            assert key not in output and endpoint not in output
            assert output.count("[redacted]") == 2
    finally:
        audit.close()
        db.close()


async def test_provider_sdk_does_not_submit_unmetered_retries():
    from nightsuper.llm import Claude

    for provider in (GPT, Claude):
        model = provider("test-placeholder", Mock())
        try:
            assert model.client.max_retries == 0
        finally:
            await model.client.close()


@pytest.mark.parametrize("status", [408, 503])
async def test_transient_gateway_failure_retries_with_a_separate_reservation(monkeypatch, status):
    import httpx
    from openai import APIStatusError

    monkeypatch.delenv("READER_MODEL", raising=False)
    monkeypatch.delenv("PLANNER_MODEL", raising=False)
    request = httpx.Request("POST", "https://model-fixture.test/responses")
    error = APIStatusError("fixture", response=httpx.Response(status, request=request), body=None)
    success = SimpleNamespace(status="completed", model="gpt-6-luna", usage=None, output=[], output_text="ok")
    model = GPT("test-placeholder", Mock())
    reserve = Mock(wraps=model.budget.reserve)
    monkeypatch.setattr(model.budget, "reserve", reserve)
    create = AsyncMock(side_effect=[error, success])
    monkeypatch.setattr(model.client.responses, "create", create)
    try:
        result = await model.request("reader", system="Read", content="input", max_tokens=100, effort="low")
        assert result.text == "ok"
        assert create.await_count == model.calls == reserve.call_count == 2
        steps = [call.args[0] for call in model.record.call_args_list]
        assert steps.count("model_request") == steps.count("model_usage_unreported") == 2
    finally:
        await model.client.close()
