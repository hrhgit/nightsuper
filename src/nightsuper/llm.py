import asyncio
import os
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from anthropic import APIError, AsyncAnthropic

from .world import read_yaml

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ModelError(Exception):
    pass


class BudgetReached(ModelError):
    pass


class ModelClient(Protocol):
    async def request(self, role: str, **params): ...


class Claude:
    def __init__(self, api_key: str, record):
        self.client = AsyncAnthropic(api_key=api_key, timeout=90, max_retries=2)
        self.record = record
        self.prices = read_yaml(Path("config/prices.yml"))
        self.budget = Decimal(os.getenv("RUN_BUDGET_USD", "3"))
        if not self.budget.is_finite() or self.budget <= 0:
            raise ValueError("RUN_BUDGET_USD must be positive")
        self.models = {role: os.getenv(f"{role.upper()}_MODEL") or DEFAULT_MODEL
                       for role in ("reader", "planner")}
        if set(self.models.values()) - self.prices.keys():
            raise ValueError("Configured model is missing a price in config/prices.yml")
        self.cost = Decimal(0)
        self.calls = 0

    async def request(self, role: str, **params):
        if self.cost >= self.budget:
            raise BudgetReached("RUN_BUDGET_USD reached")
        model = self.models[role]
        if model.startswith("claude-opus-"):
            params.update(betas=[FALLBACK_BETA], fallbacks="default")
        self.calls += 1
        try:
            response = await asyncio.create_task(
                self.client.beta.messages.create(model=model, **params)
            )
        except APIError as error:
            status = getattr(error, "status_code", None)
            self.record("model_error", role=role, model=model, status=status,
                        error=type(error).__name__, request_id=getattr(error, "request_id", None),
                        note=f"{role} HTTP {status}" if status else f"{role} {type(error).__name__}")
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
            raise ModelError("Claude returned unpriced usage") from None
        self.cost += cost
        self.record("model_usage", role=role, model=response.model, requested_model=model,
                    usage=usage, cost_usd=float(cost),
                    run_cost_usd=float(self.cost), stop_reason=response.stop_reason)
        if self.cost >= self.budget:
            raise BudgetReached("RUN_BUDGET_USD reached")
        return response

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
