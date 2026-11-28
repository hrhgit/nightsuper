from collections import defaultdict
from decimal import Decimal


class ModelError(Exception):
    pass


class ModelUnavailable(ModelError):
    pass


class BudgetReached(ModelError):
    def __init__(self, message: str, order_id=None):
        super().__init__(message)
        self.order_id = order_id


class BudgetLedger:
    """Track reported spend and reject requests whose reservation cannot fit."""

    def __init__(self, run_cap: Decimal, order_cap: Decimal):
        if any(not cap.is_finite() or cap <= 0 for cap in (run_cap, order_cap)):
            raise ValueError("Model spend caps must be positive finite amounts")
        self.run_cap = run_cap
        self.order_cap = order_cap
        self.total = Decimal(0)
        self.orders = defaultdict(Decimal)
        self.unreported = Decimal(0)
        self.unreported_orders = defaultdict(Decimal)

    def reserve(self, amount: Decimal, order_id=None) -> None:
        if self.total + self.unreported + amount > self.run_cap:
            raise BudgetReached("The next request would exceed the run budget.")
        if self.orders[order_id] + self.unreported_orders[order_id] + amount > self.order_cap and order_id is not None:
            raise BudgetReached("The next request would exceed the work-order budget.", order_id)
        if order_id is None and amount > self.order_cap:
            raise BudgetReached("Unassigned intake exceeds the work-order budget.")

    def retain_reservation(self, amount: Decimal, order_id=None) -> None:
        self.unreported += amount
        if order_id is not None:
            self.unreported_orders[order_id] += amount

    def add(self, amount: Decimal, order_id=None) -> None:
        self.total += amount
        if order_id is not None:
            self.orders[order_id] += amount

    def attribute(self, amount: Decimal, order_id: str) -> None:
        self.orders[order_id] += amount

    def check(self, order_id=None) -> None:
        if self.total >= self.run_cap:
            raise BudgetReached("The run reached its model budget.")
        if order_id is not None and self.orders[order_id] >= self.order_cap:
            raise BudgetReached("The order reached its model budget.", order_id)
