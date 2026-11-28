import asyncio
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from anthropic import APIError, AsyncAnthropic

from .budget import BudgetLedger, BudgetReached, ModelError
from .world import read_yaml

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ModelClient(Protocol):
    async def request(self, role: str, **params): ...


class Claude:
    def __init__(self, api_key: str, record):
        self.client = AsyncAnthropic(api_key=api_key, timeout=90, max_retries=2)
        self.record = record
        self.prices = read_yaml(Path("config/prices.yml"))
        from .policy import Limits

        limits = Limits.load()
        self.budget = BudgetLedger(
            Decimal(os.getenv("RUN_BUDGET_USD") or limits.run_budget_usd), limits.order_budget_usd
        )
        self.models = {role: os.getenv(f"{role.upper()}_MODEL") or DEFAULT_MODEL
                       for role in ("reader", "planner")}
        if set(self.models.values()) - self.prices.keys():
            raise ValueError("Configured model is missing a price in config/prices.yml")
        self.calls = 0

    @property
    def cost(self):
        return self.budget.total

    def _reservation(self, params, model):
        # Reserve against UTF-8 request size plus the provider's message framing
        # and a second attempt for the Opus fallback. This is a conservative
        # estimate, since the provider returns the authoritative counts later.
        rates = self.prices.values() if model.startswith("claude-opus-") else [self.prices[model]]
        input_rate = max(Decimal(str(rate["input"])) for rate in rates)
        output_rate = max(Decimal(str(rate["output"])) for rate in rates)
        input_bound = len(json.dumps(params).encode()) + 4096
        attempts = 2 if model.startswith("claude-opus-") else 1
        return attempts * (input_bound * input_rate
                           + params["max_tokens"] * output_rate) / 1_000_000

    async def request(self, role: str, **params):
        order_id = getattr(self.record, "active_order", None)
        if not isinstance(order_id, str):
            order_id = None
        model = self.models[role]
        if model.startswith("claude-opus-"):
            params.update(betas=[FALLBACK_BETA], fallbacks="default")
        reservation = self._reservation(params, model)
        try:
            self.budget.reserve(reservation, order_id)
        except BudgetReached as error:
            self.record("budget_denied", rule_ids=["R7"], scope="order" if error.order_id else "run",
                        reservation_usd=float(reservation), note=str(error))
            raise
        self.calls += 1
        self.record("model_request", role=role, model=model)
        try:
            response = await asyncio.create_task(
                self.client.beta.messages.create(model=model, **params), name=f"nightsuper:claude:{role}"
            )
        except APIError as error:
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
            raise ModelError(f"Claude {role} call failed ({status or type(error).__name__})") from None

        usage = response.usage.model_dump(exclude_none=True)
        if response.stop_reason in {"refusal", "max_tokens"}:
            details = getattr(response, "stop_details", None)
            self.record("model_stop", role=role, stop_reason=response.stop_reason,
                        stop_details=details.model_dump(exclude_none=True) if details else None)
        try:
            cost = self._cost(response)
        except (KeyError, ValueError):
            self.record("model_error", role=role, model=response.model, usage=usage,
                        error="unpriced_usage", note=f"No price for all models in {role} usage")
            raise BudgetReached("Claude returned usage without a configured price.") from None
        self.budget.add(cost, order_id)
        self.record("model_usage", role=role, model=response.model, requested_model=model,
                    usage=usage, cost_usd=float(cost),
                    run_cost_usd=float(self.cost), stop_reason=response.stop_reason)
        if cost > reservation:
            self.record("reservation_exceeded", rule_ids=["R7"], reserved_usd=float(reservation),
                        reported_usd=float(cost))
            raise BudgetReached("Provider usage exceeded the reserved spend.")
        self.budget.check(order_id)
        return response

    def restore_cost(self, db):
        for row in db.execute("""
            SELECT kind, work_order, data FROM events
            WHERE kind IN ('model_request','model_usage','model_attributed') ORDER BY id
        """):
            if row["kind"] == "model_request":
                self.calls += 1
                continue
            cost = Decimal(str(json.loads(row["data"])["cost_usd"]))
            if row["kind"] == "model_usage":
                self.budget.add(cost, row["work_order"])
            else:
                self.budget.attribute(cost, row["work_order"])

    def _cost(self, response) -> Decimal:
        def usage_cost(model, usage):
            price = self.prices[model]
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
