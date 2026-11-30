"""Resolve the facts used for workflow decisions. Raw readings stay in intake."""
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Generic, Literal, TypeVar

from .confirmation import latest_request, request_slot
from .duplicates import eligible, needs_details, reviews
from .orders import State
from .policy import Limits, quiet_release
from .reader import Window
from .workflow import (message_key, booking_withdrawn, outbounds, owned_event_uid,
                       tenant_availability, vendor_offer, visit_windows)

T = TypeVar("T")
Source = Literal["code_verified", "corroborated", "reader", "config"]


@dataclass(frozen=True)
class Fact(Generic[T]):
    value: T
    source: Source


class ConflictCode(StrEnum):
    INVOICE_UNIT_MISMATCH = "invoice_unit_mismatch"
    INVOICE_TOTAL_MISMATCH = "invoice_total_mismatch"
    INVOICE_BANK_DETAILS = "invoice_bank_details"
    INVOICE_AMOUNT = "invoice_amount"
    QUOTE_OVER_CAP = "quote_over_cap"


@dataclass(frozen=True)
class InvoiceFacts:
    id: str
    status: str
    hold_reason: str | None
    unit: Fact[str | None]
    category: Fact[str]
    amount_cents: Fact[int | None]
    account_verified: Fact[bool]


@dataclass(frozen=True)
class QuoteFacts:
    amount_cents: Fact[int | None]
    windows: Fact[list[Window]]
    needs_clarification: Fact[bool]


@dataclass(frozen=True)
class DuplicateCandidate:
    id: str
    unit: str
    category: str
    opened_at: str
    context: Fact[list[str]]
    hazard_flags: Fact[list[str]]


@dataclass(frozen=True)
class DuplicateReport:
    input_id: int
    unit: str
    category: str
    received_at: str
    context: Fact[list[str]]
    hazard_flags: Fact[list[str]]
    candidates: list[DuplicateCandidate]


@dataclass(frozen=True)
class OrderFacts:
    id: str
    unit: Fact[str]
    category: Fact[str]
    urgency: Fact[str]
    limits: Fact[Limits]
    cap_cents: Fact[int]
    tenant_id: str | None
    vendor_id: str | None
    vendor_preferences: list[str]
    quote: QuoteFacts
    invoices: list[InvoiceFacts]
    conflicts: list[ConflictCode]
    handles: list[str]
    needs_details: Fact[bool]
    duplicate_reports: list[DuplicateReport]
    history: list[dict]
    pending_timers: dict[str, datetime]
    tenant_windows: Fact[list[Window]]
    tentative_windows: Fact[list[Window]]
    bookable_slots: list[Window]
    confirmable_slots: list[Window]
    vendor_proposal_slots: list[Window]
    booking: Window | None
    booking_revision: int
    needs_reschedule: bool
    owns_booking: bool
    slot_request: dict | None
    hold: timedelta
    invoice_since: datetime | None = None

    def choice_context(self, purpose, fallback):
        """Only the facts germane to the choice cross into the model request."""
        if purpose == "duplicate":
            return {"report": asdict(self.duplicate_reports[0])}
        context = dict(unit=asdict(self.unit), category=asdict(self.category),
                       urgency=asdict(self.urgency))
        if purpose == "tenant_update":
            context["reason_code"] = fallback
        if purpose == "vendor_conflict":
            context.update(
                cap_cents=asdict(self.cap_cents),
                quote=dict(amount_cents=asdict(self.quote.amount_cents),
                           windows=dict(value=[window.model_dump(mode="json")
                                               for window in self.quote.windows.value],
                                        source=self.quote.windows.source),
                           needs_clarification=asdict(self.quote.needs_clarification)),
                invoices=[asdict(invoice) for invoice in self.invoices],
                conflicts=[conflict.value for conflict in self.conflicts],
            )
        return context


def visit_calendar_queries(db, order, now, calendar, hold):
    if calendar is None or State(order["state"]) not in {State.DISPATCHED, State.SCHEDULED}:
        return []
    tenant, _ = visit_windows(db, order)
    _, _, tentative = tenant_availability(db, order)
    uid = None
    if order["slot_start"] and order["slot_end"]:
        if not booking_withdrawn(db, order, now, tenant):
            return []
        uid = owned_event_uid(db, order["id"])
        if not uid or not calendar.owns(uid):
            return []
    return list(dict.fromkeys((max(window.start, now), window.end, uid)
                              for window in [*tenant, *tentative] if window.end > now + hold))


def read_visit_calendar(calendar, queries):
    return {(start, end, uid): calendar.free_windows(start, end, exclude_uid=uid)
            for start, end, uid in queries}


def resolve_facts(db, order, now, *, limits=None, calendar=None, hold=timedelta(),
                  availability=None) -> OrderFacts:
    limits = limits or Limits.load()
    identifier = order["id"]
    cap = min(limits.cap(order["urgency"]), order["cap_cents"] or limits.cap(order["urgency"]))
    inputs = db.execute("SELECT id,fields FROM inputs WHERE work_order=? ORDER BY id", (identifier,)).fetchall()
    tenant_id = db.execute("""
        SELECT contacts.id FROM contacts LEFT JOIN inputs
          ON inputs.sender_id=contacts.id AND inputs.work_order=?
        WHERE contacts.role='tenant' AND contacts.unit=?
        ORDER BY inputs.id IS NULL,inputs.id,contacts.rowid LIMIT 1
    """, (identifier, order["unit"])).fetchone()
    vendors = [row["id"] for row in db.execute(
        "SELECT id FROM contacts WHERE role='vendor' AND trade=? ORDER BY rowid", (order["category"],)
    )]
    conflicts = []
    offer_id, offer = vendor_offer(db, order)
    vendor = [Window.model_validate(slot) for slot in offer.get("verified_vendor_windows", [])]
    price = order["quote_cents"]
    if price is not None and price > cap:
        conflicts.append(ConflictCode.QUOTE_OVER_CAP)
    complete = bool(price and 0 < price <= cap and any(slot.start > now + hold for slot in vendor))
    quote = QuoteFacts(Fact(price, "reader"), Fact(vendor, "code_verified"),
                       Fact(False, "code_verified") if complete else
                       Fact(offer.get("needs_clarification", False), "reader"))

    holds = {
        "invoice_unit_mismatch": ConflictCode.INVOICE_UNIT_MISMATCH,
        "invoice_total_mismatch": ConflictCode.INVOICE_TOTAL_MISMATCH,
        "bank_details_changed_or_unverified": ConflictCode.INVOICE_BANK_DETAILS,
        "amount_exceeds_quote_or_unverified": ConflictCode.INVOICE_AMOUNT,
        "amount_exceeds_authority": ConflictCode.INVOICE_AMOUNT,
    }
    invoices = []
    rows = db.execute("""
        SELECT invoices.*, contacts.bank_hash AS account_on_file
        FROM invoices JOIN contacts ON contacts.id=invoices.vendor_id
        WHERE work_order=? ORDER BY input_id
    """, (identifier,)).fetchall()
    for number, row in enumerate(rows, 1):
        reason = row["hold_reason"]
        # A later invoice supersedes an earlier amount or format conflict. A bank-details
        # hold is never superseded: the order stays with the owner.
        current = number == len(rows) or reason == "bank_details_changed_or_unverified"
        if current and reason in holds and holds[reason] not in conflicts:
            conflicts.append(holds[reason])
        account_matches = bool(row["bank_hash"] and row["bank_hash"] == row["account_on_file"]
                               and reason != "bank_details_changed_or_unverified")
        invoices.append(InvoiceFacts(
            row["id"], row["status"], reason,
            Fact(None if reason == "invoice_unit_mismatch" else order["unit"], "code_verified"),
            Fact(order["category"], "code_verified"), Fact(row["amount_cents"], "code_verified"),
            Fact(account_matches, "code_verified"),
        ))

    basis, corroborated, tentative = tenant_availability(db, order)
    tenant, _ = visit_windows(db, order)
    request = latest_request(db, identifier, basis)
    reschedule = booking_withdrawn(db, order, now, tenant)
    booking = (Window(start=order["slot_start"], end=order["slot_end"])
               if order["slot_start"] and order["slot_end"] else None)
    history = outbounds(db, identifier, ("sent", "queued", "sending"))
    fresh_offer = bool(offer_id and (not reschedule or not basis or offer_id > basis))
    event_uid = owned_event_uid(db, identifier) if reschedule else None
    owns_booking = not reschedule or bool(event_uid and calendar and calendar.owns(event_uid))
    confirm_release = now + hold
    if order["urgency"] == "non_emergency":
        confirm_release = quiet_release(confirm_release, limits)
    slot_request = (dict(slot=request_slot(request), sent_at=datetime.fromisoformat(request["release_at"]),
                         accepted=bool(request["accepted"]), replied=bool(request["reply_input_id"]))
                    if request else None)
    asked = [Window.model_validate(item["payload"]["slot"]) for item in history
             if (message_key(item, order) or (None,))[0] == "confirm_slot"]
    free, unconfirmed, proposals = [], [], []
    if calendar and State(order["state"]) in {State.DISPATCHED, State.SCHEDULED} and (
            not booking or reschedule and owns_booking):
        if availability is None:
            queries = visit_calendar_queries(db, order, now, calendar, hold)
            availability = read_visit_calendar(calendar, queries)
        for windows, result in ((tenant, free), (tentative, unconfirmed)):
            for window in windows:
                if window.end <= now + hold:
                    continue
                for start, end in availability[max(window.start, now), window.end, event_uid]:
                    if result is free and window in corroborated and start > now + hold:
                        proposals.append(Window(start=start, end=end))
                    for offered in vendor if fresh_offer else []:
                        first, last = max(start, offered.start), min(end, offered.end)
                        release = now + hold if result is free else confirm_release
                        if first > release and first < last:
                            slot = Window(start=first, end=last)
                            if result is free and window not in corroborated and slot != window:
                                continue  # Independent acceptance applies to exactly that slot.
                            if slot not in result and (result is free or slot not in asked):
                                result.append(slot)

    duplicates = []
    for review in reviews(db, identifier):
        candidates = []
        for target in eligible(db, review, now, limits.duplicate_window_seconds):
            row = db.execute("SELECT * FROM work_orders WHERE id=?", (target,)).fetchone()
            reports = [field for record in db.execute(
                "SELECT fields FROM inputs WHERE work_order=? AND fields IS NOT NULL ORDER BY id", (target,)
            ) if (field := json.loads(record["fields"]))["message_kind"] == "repair_request"]
            areas = sorted({area for report in reports for area in report.get("affected_areas", [])})
            hazards = sorted({flag for report in reports for flag in report.get("hazard_flags", [])})
            candidates.append(DuplicateCandidate(target, row["unit"], row["category"], row["opened_at"],
                                                 Fact(areas, "reader"), Fact(hazards, "reader")))
        received = db.execute("SELECT received_at FROM inputs WHERE id=?", (review["input_id"],)).fetchone()[0]
        incoming = json.loads(review["fields"])
        duplicates.append(DuplicateReport(
            review["input_id"], review["unit"], review["category"], received,
            Fact(incoming.get("affected_areas", []), "reader"),
            Fact(incoming.get("hazard_flags", []), "reader"), candidates,
        ))
    return OrderFacts(
        id=identifier, unit=Fact(order["unit"], "code_verified"),
        category=Fact(order["category"], "reader"), urgency=Fact(order["urgency"], "code_verified"),
        limits=Fact(limits, "config"), cap_cents=Fact(cap, "config"),
        tenant_id=tenant_id["id"] if tenant_id else None, vendor_id=order["vendor_id"],
        vendor_preferences=vendors, quote=quote, invoices=invoices, conflicts=conflicts,
        handles=[f"$T{row['id']}" for row in inputs if row["fields"]],
        needs_details=Fact(needs_details(db, order), "code_verified"), duplicate_reports=duplicates,
        history=history, pending_timers={row["reason"]: datetime.fromisoformat(row["due_at"])
            for row in db.execute("SELECT reason,due_at FROM timers WHERE work_order=? AND NOT fired",
                                  (identifier,))},
        tenant_windows=Fact(tenant, "corroborated"), tentative_windows=Fact(tentative, "reader"),
        bookable_slots=sorted(free, key=lambda slot: (slot.start, slot.end)),
        confirmable_slots=sorted(unconfirmed, key=lambda slot: (slot.start, slot.end)),
        vendor_proposal_slots=sorted(proposals, key=lambda slot: (slot.start, slot.end)),
        booking=booking, booking_revision=order["booking_revision"], needs_reschedule=reschedule,
        owns_booking=owns_booking,
        slot_request=slot_request, hold=hold,
        invoice_since=(datetime.fromisoformat(first_invoice) if (first_invoice := db.execute("""
            SELECT min(inputs.received_at) FROM invoices JOIN inputs ON inputs.id=invoices.input_id
            WHERE invoices.work_order=?
        """, (identifier,)).fetchone()[0]) else None),
    )
