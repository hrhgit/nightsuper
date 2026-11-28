"""Recorded model exchanges and a strict comparison of replayed effects."""
from collections import deque
from datetime import datetime
from itertools import zip_longest
import json
from pathlib import Path
import re

from .budget import BudgetLedger, ModelError
from .llm import ModelResult, ToolCall
from .reader import Reading, account_fingerprint


EFFECTS = {
    "planner_proposal", "policy_verdict", "release_denied", "outbox_queued", "outbox_sent",
    "outbox_held", "outbox_voided", "tool_result", "state_changed", "owner_action_required",
    "human_touches", "invoice_held", "tenant_slot_reply", "duplicate_linked", "run_finished",
}


def record_response(record, role, result):
    row = {"role": role, "failure": result.failure}
    if role == "reader" and not result.failure:
        try:
            reading = Reading.model_validate(json.loads(result.text))
        except ValueError:
            row["invalid_reading"] = True
        else:
            fields = reading.model_dump(mode="json", exclude={"invoice_bank_account", "description"})
            fields["description"] = record.safe_text(reading.description)
            row.update(reading=fields, account_hash=account_fingerprint(reading.invoice_bank_account)[0])
    if role == "planner":
        row["calls"] = [{"name": record.safe_text(call.name),
                         "arguments": record.safe_data(call.arguments)} for call in result.calls]
    record("model_response", **row)


class ReplayMismatch(ValueError):
    pass


class Tape:
    def __init__(self, path: Path):
        self.rows = [json.loads(line) for line in path.read_text().splitlines()]
        if not self.rows or self.rows[0].get("step") != "run_started":
            raise ReplayMismatch("The trace does not start with a run record.")
        self.start = self.rows[0]
        if (not re.fullmatch(r"[a-f0-9]{12}", self.start["run_id"])
                or "hold_seconds" not in self.start
                or self.rows[-1].get("step") != "run_finished"):
            raise ReplayMismatch("This trace lacks the settings or final record required for replay.")
        self.responses = deque(row for row in self.rows if row["step"] == "model_response")
        if len(self.responses) != sum(row["step"] == "model_request" for row in self.rows):
            raise ReplayMismatch("The trace does not have one recorded response per model request.")
        self.keys = deque(row["idempotency_key"] for row in self.rows if row["step"] == "outbox_queued")

    def key(self):
        if not self.keys:
            raise ReplayMismatch("Replay queued more items than the original run.")
        key = self.keys.popleft()
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            raise ReplayMismatch("Invalid recorded outbox identifier.")
        return key


class RecordedClient:
    def __init__(self, tape, audit, limits):
        self.tape, self.record = tape, audit
        self.calls = 0
        self.budget = BudgetLedger(limits.run_budget_usd, limits.order_budget_usd)
        self.cost = self.budget.total

    async def request(self, role, *, content, **kwargs):
        if not self.tape.responses or self.tape.responses[0]["role"] != role:
            raise ReplayMismatch(f"Model call {self.calls + 1} expected a different role.")
        row = self.tape.responses.popleft()
        self.calls += 1
        self.record("model_request", role=role, provider="recorded")
        if row.get("model_error"):
            raise ModelError(row["model_error"])
        if row["failure"]:
            return ModelResult(failure=row["failure"])
        if role == "planner":
            return ModelResult(calls=tuple(ToolCall(**call) for call in row["calls"]))
        if row.get("invalid_reading"):
            return ModelResult(text="{}")
        fields = dict(row["reading"], invoice_bank_account=None)
        if row.get("account_hash"):
            candidates = re.findall(r"(?m)^\s*(?:Payee )?Bank account:\s*([0-9 -]+)[ \t]*$",
                                    json.loads(content)["input"], re.I)
            fields["invoice_bank_account"] = next(
                (value for value in candidates if account_fingerprint(value)[0] == row["account_hash"]),
                "0",  # A recorded account that matches no invoice evidence remains unverified.
            )
        return ModelResult(text=json.dumps(fields))


def effects(records):
    payments = {}
    for record in records:
        if record["step"] not in EFFECTS:
            continue
        row = {key: value for key, value in record.items()
               if key not in {"wall_time", "elapsed_seconds", "run_id", "note"}}
        if row["step"] == "run_finished":
            row.pop("model_calls", None)
            row.pop("cost_usd", None)
        result = row.get("result", {})
        if row.get("action") == "create_pending_payment" and "id" in result:
            label = f"payment:{result['invoice_id']}"
            payments[result["id"]] = label
            row["result"] = dict(result, id=label)
        if "payment_id" in row:
            row["payment_id"] = payments.setdefault(row["payment_id"], f"payment:{row['work_order']}")
        yield row


def compare(expected, actual):
    matched = 0
    for before, after in zip_longest(effects(expected), effects(actual)):
        if before != after:
            return matched, (before, after)
        matched += 1
    return matched, None
