import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field

from .confirmation import latest_request, request_slot
from .duplicates import eligible, needs_details, reviews
from .orders import EscalationReason, State
from .reader import Window
from .actions import (
    Action, BookVisit, Dispatch, Message, Payment, Proposal, ProposeTimes, SetTimer,
    Escalate, ResolveDuplicate, WorkAction, parse_action,
)
from .workflow import (
    confirmation_templates, contains, message_key, booking_withdrawn, needs_reschedule, outbounds, owned_event_uid,
    since_booking, tenant_availability, vendor_offer, vendor_queries, visit_windows,
)
from .world import Spec, read_yaml


class Limits(Spec):
    normal_usd: int
    emergency_usd: int
    invoice_tolerance_percent: int
    hourly_mail_cap: int = Field(gt=0)
    vendor_follow_up_cap: int = Field(gt=0)
    vendor_response_seconds: int = Field(gt=0)
    invoice_review_seconds: int = Field(gt=0)
    visit_completion_grace_seconds: int = Field(gt=0)
    duplicate_window_seconds: int = Field(gt=0)
    clarification_response_seconds: int = Field(gt=0)
    quiet_start: time
    quiet_end: time
    availability_day_start: time
    availability_day_end: time
    time_zone: str
    order_budget_usd: Decimal
    run_budget_usd: Decimal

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
    explanation: str | None = None
    release_at: datetime | None = None
    hold_rule: str = "R5"


ACTIVE = {State.TRIAGED, State.DISPATCHED, State.SCHEDULED, State.DONE_REPORTED,
          State.INVOICED, State.PENDING_PAYMENT, State.HELD}
STATES = {
    "message": ACTIVE,
    "resolve_duplicate": {State.TRIAGED, State.DISPATCHED, State.SCHEDULED},
    "dispatch_vendor": {State.TRIAGED, State.DISPATCHED},
    "propose_times": {State.DISPATCHED, State.SCHEDULED},
    "book_visit": {State.DISPATCHED, State.SCHEDULED},
    "set_timer": ACTIVE,
    "escalate_to_owner": {State.NEW, *ACTIVE},
    "create_pending_payment": {State.INVOICED},
    "close_work_order": {State.PENDING_PAYMENT, State.HELD},
}
TEMPLATE_ROLES = {
    "request_details": "tenant", "remind_details": "tenant",
    "acknowledgement": "tenant", "follow_up": "vendor", "vendor_confirmation": "vendor",
    "vendor_query": "vendor",
    "tenant_confirmation": "tenant", "life_safety": "tenant", "confirm_slot": "tenant",
    "vendor_reschedule_confirmation": "vendor", "tenant_reschedule_confirmation": "tenant",
}


def bank_details_held(db: sqlite3.Connection, order_id: str) -> bool:
    """An order that ever held an invoice for bank details never pays automatically."""
    return bool(db.execute("SELECT 1 FROM invoices WHERE work_order=? "
                           "AND hold_reason='bank_details_changed_or_unverified' LIMIT 1",
                           (order_id,)).fetchone())


def invoice_hold_reason(db: sqlite3.Connection, order, invoice, limits: Limits) -> str | None:
    if bank_details_held(db, order["id"]):
        return "bank_details_changed_or_unverified"
    vendor = db.execute("SELECT * FROM contacts WHERE id = ? AND role = 'vendor'",
                        (invoice["vendor_id"],)).fetchone()
    if not vendor or invoice["vendor_id"] != order["vendor_id"]:
        return "vendor_mismatch"
    if not invoice["bank_hash"] or invoice["bank_hash"] != vendor["bank_hash"]:
        return "bank_details_changed_or_unverified"
    amount, quote = invoice["amount_cents"], order["quote_cents"]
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


def invoice_visit_hold_reason(db, order, now):
    if not order["slot_start"] or not order["slot_end"]:
        return "work_not_scheduled"
    if now < datetime.fromisoformat(order["slot_end"]):
        return "visit_not_completed"
    if booking_withdrawn(db, order, now, []):
        return "visit_withdrawn"
    return None


def quiet_release(release: datetime, limits: Limits) -> datetime:
    local = release.astimezone(ZoneInfo(limits.time_zone))
    day, clock = local.date(), local.time()
    if limits.quiet_start < limits.quiet_end:
        if not limits.quiet_start <= clock < limits.quiet_end:
            return release
    elif clock >= limits.quiet_start:
        day += timedelta(days=1)
    elif clock >= limits.quiet_end:
        return release
    return datetime.combine(day, limits.quiet_end, local.tzinfo).astimezone(UTC)


def mail_conflicts(history, order, release):
    return [datetime.fromisoformat(item["at"]) for item in history if message_key(item, order)
            and abs(datetime.fromisoformat(item["at"]) - release) < timedelta(hours=1)]


def mail_capacity_release(history, order, release, limits, *, tenant_quiet=False):
    while len(conflicts := mail_conflicts(history, order, release)) >= limits.hourly_mail_cap:
        release = min(at + timedelta(hours=1) for at in conflicts)
        if tenant_quiet:
            release = quiet_release(release, limits)
    return release


def owner_mail_release(db, owner_id, release, limits, *, releasing_id=None, quiet=False):
    """Apply the owner's hourly mail cap across all work orders and intake."""
    times = [datetime.fromisoformat(row[0]) for row in db.execute("""
        SELECT release_at FROM outbox
        WHERE status IN ('sent','sending','in_doubt') AND id IS NOT ?
          AND (action='close_work_order' OR
               (action IN ('system_mail','message') AND json_extract(payload, '$.recipient_id')=?))
    """, (releasing_id, owner_id))]
    if quiet:
        release = quiet_release(release, limits)
    while len(conflicts := [at for at in times if abs(at - release) < timedelta(hours=1)]) >= limits.hourly_mail_cap:
        release = min(at + timedelta(hours=1) for at in conflicts)
        if quiet:
            release = quiet_release(release, limits)
    return release


def system_mail_release(db, order, release, limits):
    history = outbounds(db, order["id"], ("queued", "sent", "sending"))
    return mail_capacity_release(history, order, release, limits)


def evaluate(db, order, proposal: Proposal, limits: Limits, *, now: datetime,
             calendar=None, hold=timedelta(), releasing_id=None, calendar_checks=None) -> Verdict:
    action = parse_action(proposal)
    rules = []

    def denied(rule, explanation):
        return Verdict(action, tuple(rules), rule, explanation)

    name = proposal.name
    order_id = order["id"]
    state = State(order["state"])
    history = [item for item in outbounds(db, order_id, ("sent", "queued", "sending"))
               if item["id"] != releasing_id]
    sent = [item for item in history if item["status"] == "sent"]
    sent_keys = {message_key(item, order) for item in sent}
    active_vendor = order["vendor_id"]
    release = now + hold
    confirm_slot = isinstance(action, Message) and action.template == "confirm_slot"
    tenant, vendor = (visit_windows(db, order) if name in {"book_visit", "propose_times"} or confirm_slot
                      or isinstance(action, Message) and action.template.endswith("_confirmation")
                      else ([], []))
    reschedule = state == State.SCHEDULED and booking_withdrawn(db, order, now, tenant)

    rules.append("R0")
    if action is None:
        return denied("R0", "Action name or arguments are outside the tool schema.")
    if isinstance(action, WorkAction) and action.work_order != order_id:
        return denied("R0", "The action names a different work order.")
    if state not in STATES[name]:
        # A held invoice gets a payment-specific verdict for a payment attempt.
        if not (name == "create_pending_payment" and state in {State.HELD, State.PENDING_PAYMENT}):
            return denied("R0", f"{name} is unavailable in {state}.")
    pending_reviews = reviews(db, order_id)
    duplicate_review_escalation = (bool(pending_reviews) and
                                   isinstance(action, Escalate) and
                                   action.reason_code == EscalationReason.NEEDS_REVIEW)
    if isinstance(action, ResolveDuplicate):
        review = next((row for row in pending_reviews if row["input_id"] == action.input_id), None)
        if not review or (action.decision == "link" and action.target_order not in
                          eligible(db, review, now, limits.duplicate_window_seconds)):
            return denied("R0", "There is no eligible duplicate decision for that target.")
        if action.decision == "separate" and action.target_order is not None:
            return denied("R0", "A separate order must not name a link target.")
    elif pending_reviews and not duplicate_review_escalation:
        return denied("R0", "Resolve the pending report before other scheduling decisions.")
    safe_sent = any(key and key[0] == "life_safety" for key in sent_keys)
    if order["urgency"] == "immediate_emergency":
        if not (isinstance(action, Message) and action.template == "life_safety"
                or isinstance(action, SetTimer) and action.timer_reason == "mail_capacity" and not safe_sent
                or name == "escalate_to_owner" and safe_sent):
            return denied("R0", "Send the fixed life-safety notice, then escalate to the owner.")
    waiting = needs_details(db, order) and order["urgency"] != "immediate_emergency"
    details_sent = [item for item in sent if (key := message_key(item, order)) and
                    key[0] in {"request_details", "remind_details"}]
    reply_due = (datetime.fromisoformat(details_sent[-1]["at"]) + timedelta(
        seconds=limits.clarification_response_seconds) if details_sent else None)
    if waiting and name == "dispatch_vendor":
        return denied("R0", "The tenant has not identified the repair.")
    if waiting and name == "escalate_to_owner" and not duplicate_review_escalation and (
            len(details_sent) < 2 or now < reply_due):
        return denied("R0", "Ask the tenant and allow one reminder before escalating.")
    if isinstance(action, Message) and action.template in {"request_details", "remind_details"}:
        if not waiting or (action.template == "remind_details" and (not reply_due or now < reply_due)):
            return denied("R0", "A clarification request or reminder is not due.")
    if isinstance(action, SetTimer):
        if action.delay_seconds <= 0:
            return denied("R0", "A check-back timer must be in the future.")
        try:
            now + timedelta(seconds=action.delay_seconds)
        except OverflowError:
            return denied("R0", "The timer falls outside the supported calendar.")
        if db.execute("SELECT 1 FROM timers WHERE work_order=? AND reason=? AND NOT fired",
                      (order_id, action.timer_reason)).fetchone():
            return denied("R0", "A timer for this reason is already pending.")
    if isinstance(action, Message):
        if (action.slot is not None) != confirm_slot:
            return denied("R0", "Only confirm_slot takes a slot, and it requires one.")
        if confirm_slot and (state not in {State.DISPATCHED, State.SCHEDULED}
                             or state == State.SCHEDULED and not reschedule):
            return denied("R0", "This order is not awaiting a new booking.")
        if action.template in TEMPLATE_ROLES and TEMPLATE_ROLES[action.template] != action.recipient_role:
            return denied("R0", "The template is for a different recipient role.")
        if (action.recipient_role == "tenant" and order["urgency"] == "immediate_emergency"
                and not safe_sent and action.template != "life_safety"):
            return denied("R0", "The tenant's life-safety notice has not been sent.")
        if action.template == "life_safety" and order["urgency"] != "immediate_emergency":
            return denied("R0", "The order has no immediate life-safety hazard.")
        if action.template == "follow_up" and (state != State.DISPATCHED or order["quote_cents"]):
            return denied("R0", "The order is not waiting for a vendor response.")
        if action.template == "vendor_query":
            conflict = None
            if order["quote_cents"] and order["quote_cents"] > min(order["cap_cents"] or 0,
                                                                    limits.cap(order["urgency"])):
                conflict = "quote_over_cap"
            else:
                conflict = next((row["hold_reason"] for row in db.execute(
                    "SELECT hold_reason FROM invoices WHERE work_order=? AND status='held' ORDER BY input_id DESC",
                    (order_id,)) if row["hold_reason"] in {
                        "invoice_amount", "amount_exceeds_quote_or_unverified", "amount_exceeds_authority",
                        "invoice_total_mismatch", "invoice_unit_mismatch",
                    }), None)
            if state not in {State.DISPATCHED, State.HELD} or conflict is None:
                return denied("R0", "There is no payable conflict that a vendor query can resolve.")
            if vendor_queries(db, order, history, quote_conflict=conflict == "quote_over_cap"):
                return denied("R0", "This conflict already has a vendor query.")
            if any(row["hold_reason"] == "bank_details_changed_or_unverified" for row in
                   db.execute("SELECT hold_reason FROM invoices WHERE work_order=?", (order_id,))):
                return denied("R0", "Changed bank details require owner review without contacting the sender.")
        if action.template.endswith("_confirmation") and (
                state not in {State.SCHEDULED, State.DONE_REPORTED, State.INVOICED,
                              State.PENDING_PAYMENT, State.HELD}
                or not order["slot_start"] or booking_withdrawn(db, order, now, tenant)
                or action.template not in confirmation_templates(order)):
            return denied("R0", "There is no current booking for this confirmation template.")
    if name == "close_work_order":
        has_payment = db.execute("""
            SELECT 1 FROM payments JOIN invoices ON invoices.id=payments.invoice_id
            WHERE invoices.work_order=? AND payments.status IN ('pending','approved')
        """, (order_id,)).fetchone()
        confirmed = confirmation_templates(order)
        confirmation_history = since_booking(sent)
        present = {key[0] for item in confirmation_history if (key := message_key(item, order))}
        if not has_payment or not confirmed <= present:
            return denied("R0", "A pending payment or a visit confirmation is still outstanding.")
        last_payment = next((item for item in reversed(sent)
                             if item["action"] == "create_pending_payment"), None)
        if state == State.PENDING_PAYMENT and (last_payment is None or now <
                datetime.fromisoformat(last_payment["at"]) + timedelta(seconds=limits.invoice_review_seconds)):
            return denied("R0", "The post-payment invoice review window is still open.")
    if name in {"propose_times", "book_visit"} and not active_vendor:
        return denied("R0", "There is no active vendor for this visit.")
    if name == "book_visit" and not vendor_offer(db, order)[0]:
        return denied("R0", "The active vendor has not offered a visit window.")
    if name in {"book_visit", "propose_times"} and state == State.SCHEDULED and not reschedule:
        return denied("R0", "The current booking is still inside the tenant's availability.")

    if isinstance(action, (Message, Dispatch)) or name in {"propose_times", "close_work_order"}:
        rules.append("R1")
        if isinstance(action, Message):
            recipient_id, role = action.recipient_id, action.recipient_role
        elif isinstance(action, Dispatch):
            recipient_id, role = action.vendor_id, "vendor"
        elif name == "propose_times":
            recipient_id, role = active_vendor, "vendor"
        else:
            owner = db.execute("SELECT id FROM contacts WHERE role='owner'").fetchone()
            recipient_id, role = owner["id"] if owner else None, "owner"
        contact = db.execute("SELECT * FROM contacts WHERE id=?", (recipient_id,)).fetchone()
        if (not contact or contact["role"] != role
                or (role == "tenant" and contact["unit"] != order["unit"])
                or (role == "vendor" and not isinstance(action, Dispatch)
                    and (recipient_id != active_vendor or ("dispatch", recipient_id) not in sent_keys))):
            return denied("R1", "The recipient is not an eligible contact on this order.")
        if isinstance(action, Message):
            for handle in action.handles:
                row = db.execute("SELECT sender_id FROM inputs WHERE '$T' || id=? AND work_order=?",
                                 (handle, order_id)).fetchone()
                if not row or (role == "tenant" and row["sender_id"] != recipient_id):
                    return denied("R1", "The recipient is not authorized to receive this quotation.")

    if isinstance(action, (Dispatch, BookVisit)):
        rules.append("R2")
        if isinstance(action, Dispatch):
            if contact["trade"] != order["category"]:
                return denied("R2", "Vendor trade does not match the work-order category.")
            if any(message_key(item, order) == ("dispatch", action.vendor_id) for item in history):
                return denied("R2", "That vendor was already dispatched or is queued on this order.")
            if not 0 < action.not_to_exceed_cents <= limits.cap(order["urgency"]):
                return denied("R2", f"The dispatch cap is {limits.cap(order['urgency'])} cents.")
            if active_vendor and order["quote_cents"]:
                return denied("R2", "The current vendor has an unresolved quote.")
        elif not order["quote_cents"] or order["quote_cents"] > min(
                order["cap_cents"] or 0, limits.cap(order["urgency"])):
            return denied("R2", "There is no quote within the dispatch and work-order caps.")

    if isinstance(action, Payment):
        rules.append("R3")
        invoice = db.execute("SELECT * FROM invoices WHERE id=? AND work_order=?",
                             (action.invoice_id, order_id)).fetchone()
        reason = (invoice_hold_reason(db, order, invoice, limits)
                  or invoice_visit_hold_reason(db, order, now)) if invoice else "invoice_not_on_order"
        if (state != State.INVOICED or not invoice or invoice["status"] != "verified" or reason
                or any(item["action"] == name for item in history)):
            return denied("R3", f"Invoice is not payable ({reason or 'state, status, or existing request'}).")

    tenant_quiet = (isinstance(action, Message) and action.recipient_role == "tenant"
                    and order["urgency"] == "non_emergency")
    hold_rule = "R5"
    if tenant_quiet:
        rules.append("R5")
        release = quiet_release(release, limits)

    if name in {"message", "dispatch_vendor", "propose_times", "close_work_order"}:
        rules.append("R4")
        if isinstance(action, Message):
            key = action.template, action.recipient_id
        elif name == "propose_times":
            key = name, active_vendor
        else:
            key = None
        duplicate_history = (since_booking(history) if key
                             and (key[0].endswith("_confirmation") or name == "propose_times")
                             else history)
        # A vendor query is limited per conflict below, not per order.
        if key and key[0] not in {"follow_up", "update", "confirm_slot", "vendor_query"} and any(
                message_key(item, order) == key for item in duplicate_history):
            return denied("R4", "This template is already queued or sent to that recipient.")
        checks_vendor = (isinstance(action, Dispatch) and active_vendor
                         or isinstance(action, Message) and action.template == "follow_up")
        if checks_vendor:
            followups = [item for item in history
                         if message_key(item, order) == ("follow_up", active_vendor)]
            if isinstance(action, Message) and len(followups) >= limits.vendor_follow_up_cap:
                return denied("R4", "This vendor has reached its follow-up cap.")
            if isinstance(action, Dispatch) and len(followups) < limits.vendor_follow_up_cap:
                return denied("R4", "The current vendor has follow-ups remaining.")
            contacts = followups or [item for item in history
                                     if message_key(item, order) == ("dispatch", active_vendor)]
            if contacts and release < datetime.fromisoformat(contacts[-1]["at"]) + timedelta(
                    seconds=limits.vendor_response_seconds):
                return denied("R4", "The current vendor's response window is still open.")
        if isinstance(action, Message) and action.template == "vendor_query":
            quote_conflict = bool(order["quote_cents"] and order["quote_cents"] > min(
                order["cap_cents"] or 0, limits.cap(order["urgency"])))
            if any(message_key(item, order) == ("vendor_query", active_vendor) for item in
                   vendor_queries(db, order, history, quote_conflict=quote_conflict)):
                return denied("R4", "A vendor query has already been sent for this conflict.")
        if releasing_id is not None:
            next_release = mail_capacity_release(sent, order, release, limits, tenant_quiet=tenant_quiet)
            if next_release > release:
                release, hold_rule = next_release, "R4"
        elif len(mail_conflicts(history, order, release)) >= limits.hourly_mail_cap:
            return denied("R4", "The order has reached its hourly mail cap.")

    if isinstance(action, (ProposeTimes, BookVisit)) or confirm_slot:
        rules.append("R6")
        basis, corroborated, unconfirmed = tenant_availability(db, order)
        requested = latest_request(db, order_id, basis)
        confirmed = request_slot(requested) if requested and requested["accepted"] else None
        if confirm_slot:
            prior = [item for item in history if message_key(item, order) == key]
            if any(item["status"] != "sent" for item in prior) or (
                    requested and not requested["reply_input_id"] and request_slot(requested).start > now):
                return denied("R6", "A confirmation request is already pending.")
            if any(Window.model_validate(item["payload"]["slot"]) == action.slot for item in prior):
                return denied("R6", "The tenant has already been asked about this slot.")
        uid = owned_event_uid(db, order_id) if reschedule else None
        if reschedule and (isinstance(action, BookVisit) or confirm_slot):
            offer_id, _ = vendor_offer(db, order)
            if basis and (not offer_id or offer_id <= basis):
                return denied("R6", "A withdrawn booking requires a fresh vendor offer.")
        if (isinstance(action, BookVisit) or confirm_slot) and reschedule and (
                not uid or calendar is None or not calendar.owns(uid)):
            return denied("R6", "The current event was not created by this agent.")
        slots = action.slots if isinstance(action, ProposeTimes) else [action.slot]
        if not 1 <= len(slots) <= 3:
            return denied("R6", "A time proposal must contain one to three slots.")
        for slot in slots:
            if slot.start <= release:
                return denied("R6", "The slot starts before the action can release.")
            tenant_windows = unconfirmed if confirm_slot else corroborated
            if not contains(tenant_windows, slot) and (confirm_slot or slot != confirmed):
                return denied("R6", "The slot needs independently verified tenant availability.")
            if (isinstance(action, BookVisit) or confirm_slot) and not contains(vendor, slot):
                return denied("R6", "The slot is outside the vendor's offered availability.")
            if calendar is None:
                return denied("R6", "Calendar availability could not be verified.")
            if calendar_checks is not None:
                calendar_checks.append((slot.start, slot.end, uid))
                continue
            if not calendar.is_free(slot.start, slot.end, **({"exclude_uid": uid} if uid else {})):
                return denied("R6", "The slot overlaps an existing calendar event.")

    if isinstance(action, Message):
        rules.append("R8")
        if action.template not in {"update", "acknowledgement", "follow_up"} \
                and (action.body is not None or action.handles):
            return denied("R8", "Fixed templates do not accept replacement text or handles.")
        if action.body and "sent by an ai assistant" in action.body.casefold():
            return denied("R8", "The disclosure footer is added by code.")

    return Verdict(action, tuple(rules), release_at=release, hold_rule=hold_rule)


def disclose(body: str, property_name: str) -> str:
    return f"{body.rstrip()}\n\nSent by an AI assistant on behalf of the owner of {property_name}."


def withdrawn_visit(db, order, now, calendar):
    if not order["slot_start"] or not order["vendor_id"]:
        return None
    uid = owned_event_uid(db, order["id"])
    if not uid or not calendar.owns(uid):
        return None
    end = order["slot_end"]
    as_of = end if end and now >= datetime.fromisoformat(end) else None
    basis, _, tentative = tenant_availability(db, order, as_of=as_of)
    windows, _ = visit_windows(db, order, as_of=as_of)
    if not basis or not needs_reschedule(order, [*windows, *tentative]):
        return None
    change = db.execute("SELECT received_at, fields FROM inputs WHERE id=?", (basis,)).fetchone()
    latest_booking = next((item for item in reversed(outbounds(db, order["id"]))
                           if item["action"] == "book_visit"), None)
    if (json.loads(change["fields"]).get("needs_clarification")
            or latest_booking and datetime.fromisoformat(change["received_at"]) <= datetime.fromisoformat(latest_booking["at"])):
        return None
    vendor = db.execute("SELECT email FROM contacts WHERE id=? AND role='vendor'", (order["vendor_id"],)).fetchone()
    if vendor and vendor["email"].casefold().endswith(".test"):
        return dict(uid=uid, recipient_id=order["vendor_id"], revision=order["booking_revision"])


def linked_report_recipient(db, work_order, recipient_id, input_id):
    reports = db.execute("""
        SELECT inputs.id FROM inputs JOIN duplicate_reviews ON input_id=inputs.id
        JOIN contacts ON contacts.id=inputs.sender_id
        WHERE inputs.work_order=? AND inputs.sender_id=? AND contacts.role='tenant'
          AND duplicate_reviews.decision='link' AND (? IS NULL OR inputs.id=?)
    """, (work_order, recipient_id, input_id, input_id)).fetchall()
    return len(reports) == 1
