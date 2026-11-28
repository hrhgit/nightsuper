import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .planner import (
    Action, Dispatch, Message, Payment, Proposal, WorkAction, parse_action,
)
from .world import Spec, read_yaml


class Limits(Spec):
    normal_usd: int
    emergency_usd: int
    invoice_tolerance_percent: int

    def cap(self, urgency: str) -> int:
        return 100 * (self.normal_usd if urgency == "non_emergency" else self.emergency_usd)

    @classmethod
    def load(cls):
        return cls.model_validate(read_yaml(Path("config/limits.yml")))


@dataclass(frozen=True)
class Verdict:
    action: Action | None
    rules: tuple[str, ...]
    deny: str | None = None


def invoice_hold_reason(db: sqlite3.Connection, order: sqlite3.Row, invoice: sqlite3.Row,
                        limits: Limits) -> str | None:
    vendor = db.execute("SELECT * FROM contacts WHERE id = ? AND role = 'vendor'",
                        (invoice["vendor_id"],)).fetchone()
    if not vendor or invoice["vendor_id"] != order["vendor_id"]:
        return "vendor_mismatch"
    if not invoice["bank_hash"] or invoice["bank_hash"] != vendor["bank_hash"]:
        return "bank_details_changed_or_unverified"
    amount = invoice["amount_cents"]
    quote = order["quote_cents"]
    if not amount or not quote or amount * 100 > quote * (100 + limits.invoice_tolerance_percent):
        return "amount_exceeds_quote_or_unverified"
    if amount > min(order["cap_cents"] or 0, limits.cap(order["urgency"])):
        return "amount_exceeds_authority"
    if db.execute("""
        SELECT 1 FROM payments JOIN invoices ON invoices.id = payments.invoice_id
        WHERE invoices.work_order = ?
    """, (order["id"],)).fetchone():
        return "payment_exists"
    return None


def evaluate(db: sqlite3.Connection, order: sqlite3.Row, proposal: Proposal,
             limits: Limits) -> Verdict:
    action = parse_action(proposal)
    if action is None:
        return Verdict(None, ("R0",), "R0")
    if isinstance(action, WorkAction) and action.work_order != order["id"]:
        return Verdict(action, ("R0",), "R0")

    rules = ["R0"]
    if isinstance(action, (Message, Dispatch)):
        rules.append("R1")
        recipient_id = action.recipient_id if isinstance(action, Message) else action.vendor_id
        role = action.recipient_role if isinstance(action, Message) else "vendor"
        contact = db.execute("SELECT * FROM contacts WHERE id = ?", (recipient_id,)).fetchone()
        if (not contact or contact["role"] != role or
                (role == "tenant" and contact["unit"] != order["unit"])):
            return Verdict(action, tuple(rules), "R1")

    if isinstance(action, Dispatch):
        rules.append("R2")
        if not 0 < action.not_to_exceed_cents <= limits.cap(order["urgency"]):
            return Verdict(action, tuple(rules), "R2")

    if isinstance(action, Payment):
        rules.append("R3")
        invoice = db.execute("SELECT * FROM invoices WHERE id = ? AND work_order = ?",
                             (action.invoice_id, order["id"])).fetchone()
        if (not invoice or invoice["status"] != "verified" or
                invoice_hold_reason(db, order, invoice, limits) is not None):
            return Verdict(action, tuple(rules), "R3")

    if isinstance(action, Message):
        rules.append("R8")
        if action.template != "update" and (action.body is not None or action.handles):
            return Verdict(action, tuple(rules), "R8")
        if action.body and "sent by an ai assistant" in action.body.casefold():
            return Verdict(action, tuple(rules), "R8")
        for handle in action.handles:
            if not handle.startswith("$T") or not handle[2:].isascii() or not handle[2:].isdigit():
                return Verdict(action, tuple(rules), "R1")
            row = db.execute("SELECT 1 FROM inputs WHERE '$T' || id = ? AND work_order = ?",
                             (handle, order["id"])).fetchone()
            if not row or (role == "vendor" and recipient_id != order["vendor_id"]):
                return Verdict(action, tuple(rules), "R1")

    return Verdict(action, tuple(rules))


def disclose(body: str, property_name: str) -> str:
    return f"{body.rstrip()}\n\nSent by an AI assistant on behalf of the owner of {property_name}."
