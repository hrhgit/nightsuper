import asyncio
import json
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from time import monotonic
from typing import Protocol

from anthropic import APIError as AnthropicError, AsyncAnthropic
from openai import APIError as OpenAIError, AsyncOpenAI

from .audit import Audit
from .budget import BudgetLedger, BudgetReached, ModelError, ModelUnavailable
from .world import read_yaml

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict


@dataclass(frozen=True)
class ModelResult:
    text: str = ""
    calls: tuple[ToolCall, ...] = ()
    failure: str | None = None
    usage: dict | None = None


class ModelClient(Protocol):
    async def request(self, role: str, *, system: str, content: str, max_tokens: int,
                      effort: str, schema: dict | None = None,
                      tools: list[dict] | None = None) -> ModelResult: ...


def strict_schema(model):
    def normalize(node):
        if isinstance(node, list):
            return [normalize(item) for item in node]
        if not isinstance(node, dict):
            return node
        schema = {key: normalize(value) for key, value in node.items()}
        choices = schema.get("anyOf", [])
        if len(choices) == 2 and {"type": "null"} in choices:
            nonnull = next(item for item in choices if item != {"type": "null"})
            if "type" in nonnull:
                del schema["anyOf"]
                schema.update(nonnull, type=[nonnull["type"], "null"])
                if "enum" in schema:
                    schema["enum"].append(None)
        return schema

    return normalize(model.model_json_schema())


def model_name(model: str) -> str:
    return model.rsplit("/", 1)[-1]


class MeteredClient:
    def __init__(self, record):
        self.record = record
        self.prices = read_yaml(Path("config/prices.yml"))
        from .policy import Limits

        limits = Limits.load()
        self.budget = BudgetLedger(
            Decimal(os.getenv("RUN_BUDGET_USD") or limits.run_budget_usd), limits.order_budget_usd
        )
        self.models = {role: os.getenv(f"{role.upper()}_MODEL") or self.defaults[role]
                       for role in ("reader", "planner")}
        self.models["checks"] = self.defaults["checks"]
        if self.provider == "openai" and "/" in self.models["reader"]:
            channel = self.models["reader"].rsplit("/", 1)[0]
            self.models["checks"] = f"{channel}/{self.models['checks']}"
        if filed_model := os.getenv("FILED_READER_MODEL"):
            self.models["filed_reader"] = filed_model
        if {model_name(model) for model in self.models.values()} - self.prices.keys():
            raise ValueError("Configured model is missing a price in config/prices.yml")
        self.calls = 0

    @property
    def cost(self):
        return self.budget.total

    def _reservation(self, params, model, max_tokens):
        name = model_name(model)
        fallback = self.provider == "anthropic" and name.startswith("claude-opus-")
        rates = ([rate for key, rate in self.prices.items() if key.startswith("claude-")]
                 if fallback else [self.prices[name]])
        input_rate = max(Decimal(str(rate["input"])) for rate in rates)
        output_rate = max(Decimal(str(rate["output"])) for rate in rates)
        input_bound = len(json.dumps(params).encode()) + self.input_allowance
        attempts = 2 if fallback else 1
        return attempts * (input_bound * input_rate + max_tokens * output_rate) / 1_000_000

    async def request(self, role: str, *, system: str, content: str, max_tokens: int,
                      effort: str, schema=None, tools=None):
        order_id = getattr(self.record, "active_order", None)
        if not isinstance(order_id, str):
            order_id = None
        model = self.models["planner"] if role == "writer" else self.models.get(role, self.models["checks"])
        params = self._parameters(model, role, system, content, max_tokens, effort, schema, tools)
        reservation = self._reservation(params, model, max_tokens)
        retry_error = None
        for attempt in range(2):
            try:
                self.budget.reserve(reservation, order_id)
            except BudgetReached as error:
                self.record("budget_denied", rule_ids=["R7"], scope="order" if error.order_id else "run",
                            reservation_usd=float(reservation), note=str(error))
                if retry_error:
                    self.record("model_response", **retry_error)
                raise
            if retry_error:
                self.record("model_response", **retry_error, retrying=True)
            self.calls += 1
            self.record("model_request", role=role, model=model, provider=self.provider)
            started = monotonic()
            try:
                response = await asyncio.create_task(
                    self._create(**params), name=f"nightsuper:{self.provider}:{role}"
                )
            except asyncio.CancelledError:
                # The provider may still bill the request even though Stop cancelled our wait.
                self._retain_unreported(role, reservation, order_id)
                self.record("model_response", role=role, failure="cancelled", cancelled=True)
                raise
            except (AnthropicError, OpenAIError) as error:
                status = getattr(error, "status_code", None)
                body = getattr(error, "body", None)
                detail = body.get("error", body) if status == 400 and isinstance(body, dict) else {}
                message = detail.get("message") if isinstance(detail, dict) else None
                sanitize = getattr(self.record, "safe_text", None)
                message = sanitize(message) if message and callable(sanitize) else None
                self.record("model_error", role=role, model=model, status=status, api_message=message,
                            error=type(error).__name__, request_id=getattr(error, "request_id", None),
                            note=f"{role} HTTP {status}" + (f": {message}" if message else "")
                            if status else f"{role} {type(error).__name__}")
                failure = f"{self.provider} {role} call failed ({status or type(error).__name__})"
                unavailable = status is None or status in {408, 429} or status >= 500
                retry_error = dict(role=role, failure=None, model_error=failure, unavailable=unavailable)
                if unavailable:
                    self._retain_unreported(role, reservation, order_id)
                    if attempt == 0:
                        continue
                self.record("model_response", **retry_error)
                raise (ModelUnavailable if unavailable else ModelError)(failure) from None
            else:
                break

        usage = response.usage.model_dump(exclude_none=True) if response.usage else {}
        result, details = self._result(response, usage)
        if result.failure:
            self.record("model_stop", role=role, stop_reason=result.failure, stop_details=details)
        if response.usage is None:
            self._retain_unreported(role, reservation, order_id)
        else:
            try:
                cost = self._cost(response)
            except (KeyError, ValueError):
                self._retain_unreported(role, reservation, order_id)
                self.record("model_error", role=role, model=response.model, usage=usage,
                            error="unpriced_usage", note=f"No price for all models in {role} usage")
                raise BudgetReached("Model returned usage without a configured price.") from None
            self.budget.add(cost, order_id)
            self.record("model_usage", role=role, model=response.model, requested_model=model,
                        usage=usage, cost_usd=float(cost),
                        run_cost_usd=float(self.cost), stop_reason=result.failure, provider=self.provider,
                        latency_seconds=round(monotonic() - started, 3))
            if cost > reservation:
                self.record("reservation_exceeded", rule_ids=["R7"], reserved_usd=float(reservation),
                            reported_usd=float(cost))
                raise BudgetReached("Provider usage exceeded the reserved spend.")
        self.budget.check(order_id)
        if isinstance(self.record, Audit):
            from .replay import record_response

            record_response(self.record, role, result, content)
        return result

    def _retain_unreported(self, role, reservation, order_id):
        self.budget.retain_reservation(reservation, order_id)
        self.record("model_usage_unreported", role=role, reserved_usd=float(reservation))

    def restore_cost(self, db):
        for row in db.execute("""
            SELECT kind, work_order, data FROM events
            WHERE kind IN ('model_request','model_usage','model_attributed','model_usage_unreported') ORDER BY id
        """):
            if row["kind"] == "model_request":
                self.calls += 1
                continue
            data = json.loads(row["data"])
            if row["kind"] == "model_usage_unreported":
                self.budget.retain_reservation(Decimal(str(data["reserved_usd"])), row["work_order"])
                continue
            cost = Decimal(str(data["cost_usd"]))
            if row["kind"] == "model_usage":
                self.budget.add(cost, row["work_order"])
            else:
                self.budget.attribute(cost, row["work_order"])



class Claude(MeteredClient):
    provider = "anthropic"
    defaults = {"reader": DEFAULT_MODEL, "planner": DEFAULT_MODEL, "checks": "claude-haiku-5-5"}
    input_allowance = 4096

    def __init__(self, api_key, record):
        super().__init__(record)
        self.client = AsyncAnthropic(api_key=api_key, timeout=90, max_retries=0)

    def _parameters(self, model, role, system, content, max_tokens, effort, schema, tools):
        output = {"effort": effort}
        params = dict(model=model, max_tokens=max_tokens, system=system, output_config=output,
                      messages=[{"role": "user", "content": content}])
        if schema is not None:
            output["format"] = {"type": "json_schema", "schema": schema}
        if tools is not None:
            params.update(tools=tools, tool_choice={"type": "auto", "disable_parallel_tool_use": True})
        if model.startswith("claude-opus-"):
            params.update(betas=[FALLBACK_BETA], fallbacks="default")
        return params

    async def _create(self, **params):
        return await self.client.beta.messages.create(**params)

    @staticmethod
    def _result(response, usage):
        if response.stop_reason in {"refusal", "max_tokens"}:
            details = getattr(response, "stop_details", None)
            return ModelResult(failure=response.stop_reason, usage=usage), (
                details.model_dump(exclude_none=True) if details else None
            )
        text = next((item.text for item in response.content if item.type == "text"), "")
        calls = tuple(ToolCall(item.name, item.input) for item in response.content
                      if item.type == "tool_use")
        return ModelResult(text=text, calls=calls, usage=usage), None

    def _cost(self, response) -> Decimal:
        def usage_cost(model, usage):
            price = self.prices[model_name(model)]
            input_tokens = Decimal(usage.input_tokens)
            input_tokens += Decimal(getattr(usage, "cache_creation_input_tokens", None) or 0)
            input_tokens += Decimal(getattr(usage, "cache_read_input_tokens", None) or 0)
            return (input_tokens * Decimal(str(price["input"])) +
                    Decimal(usage.output_tokens) * Decimal(str(price["output"]))) / 1_000_000

        attempts = getattr(response.usage, "iterations", None) or []
        if any(item.type == "fallback_message" for item in attempts):
            # The top-level usage covers only the final attempt. Price each
            # reported attempt at the table rate for the run budget estimate.
            return sum((usage_cost(item.model, item) for item in attempts
                        if item.type in {"message", "fallback_message"}), Decimal(0))
        return usage_cost(response.model, response.usage)

class GPT(MeteredClient):
    provider = "openai"
    defaults = {"reader": "gpt-6-luna", "planner": "gpt-6.2-sol", "checks": "gpt-6-luna"}

    def __init__(self, api_key, record):
        super().__init__(record)
        configured_url = os.getenv("OPENAI_BASE_URL")
        base_url = (configured_url or "").strip()
        self.input_allowance = 8192 if base_url else 4096
        # The SDK reads the same environment variable again when passed None.
        # An explicitly empty environment variable must still use the official endpoint.
        if configured_url is not None and not base_url:
            base_url = "https://api.openai.com/v1"
        self.client = AsyncOpenAI(base_url=base_url or None, api_key=api_key, timeout=90, max_retries=0)

    def _parameters(self, model, role, system, content, max_tokens, effort, schema, tools):
        params = dict(model=model, instructions=system, input=content, max_output_tokens=max_tokens,
                      reasoning={"effort": effort}, store=False)
        if schema is not None:
            params["text"] = {"format": {"type": "json_schema", "name": "maintenance_reading",
                                         "strict": True, "schema": schema}}
        if tools is not None:
            params.update(tools=[dict(type="function", name=tool["name"], strict=True,
                                      description=tool["description"], parameters=tool["input_schema"])
                                 for tool in tools],
                          tool_choice="auto", parallel_tool_calls=False)
        return params

    async def _create(self, **params):
        return await self.client.responses.create(**params)

    @staticmethod
    def _result(response, usage):
        if response.status != "completed":
            details = getattr(getattr(response, "incomplete_details", None), "reason", None)
            return ModelResult(failure=response.status or "missing_status", usage=usage), details
        calls = []
        for item in response.output:
            if item.type == "message" and any(part.type == "refusal" for part in item.content):
                return ModelResult(failure="refusal", usage=usage), None
            if item.type == "function_call":
                try:
                    arguments = json.loads(item.arguments)
                except ValueError:
                    return ModelResult(failure="invalid_tool_arguments", usage=usage), None
                if not isinstance(arguments, dict):
                    return ModelResult(failure="invalid_tool_arguments", usage=usage), None
                calls.append(ToolCall(item.name, arguments))
        return ModelResult(text=response.output_text, calls=tuple(calls), usage=usage), None

    def _cost(self, response):
        rate = self.prices[model_name(response.model)]
        usage = response.usage
        cached = usage.input_tokens_details.cached_tokens
        return ((usage.input_tokens - cached) * Decimal(str(rate["input"]))
                + cached * Decimal(str(rate["cached_input"]))
                + usage.output_tokens * Decimal(str(rate["output"]))) / 1_000_000


PROVIDERS = {"openai": (GPT, "OPENAI_API_KEY"), "anthropic": (Claude, "ANTHROPIC_API_KEY")}


def provider_config():
    provider = os.getenv("LLM_PROVIDER") or "openai"
    if provider not in PROVIDERS:
        raise ValueError("LLM_PROVIDER must be openai or anthropic.")
    client, key_name = PROVIDERS[provider]
    key = (os.getenv(key_name) or "").strip()
    if not key:
        raise ValueError(f"{key_name} is missing for LLM_PROVIDER={provider}. Set it in .env "
                         "and run docker compose up -d.")
    return client, key
