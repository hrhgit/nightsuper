"""Deterministic workflow transitions. The runner checks each action with policy."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil

from .facts import OrderFacts
from .orders import EscalationReason, State, TERMINAL
from .actions import Proposal
from .policy import mail_capacity_release, quiet_release
from .workflow import since_booking


@dataclass(frozen=True)
class Auto:
    action: Proposal


@dataclass(frozen=True)
class Wait:
    reason: str
    until: datetime


@dataclass(frozen=True)
class Option:
    option_id: str
    action: Proposal

    @property
    def update(self):
        return self.action.arguments.get("template") == "update"

    def public(self):
        return dict(option_id=self.option_id, action=self.action.name,
                    arguments={key: value for key, value in self.action.arguments.items()
                               if key not in {"reason", "work_order", "body", "handles"}})


@dataclass(frozen=True)
class Choose:
    purpose: str
    options: tuple[Option, ...]
    fallback: EscalationReason = EscalationReason.NEEDS_REVIEW


@dataclass(frozen=True)
class Escalate:
    reason_code: EscalationReason


Step = Auto | Wait | Choose | Escalate


def work(facts, name, **arguments):
    return Proposal(name, dict(work_order=facts.id, reason="Workflow transition.", **arguments))


def message(role, recipient, template, *, slot=None):
    return Proposal("message", dict(reason="Workflow transition.", recipient_role=role,
                                    recipient_id=recipient, template=template, body=None,
                                    handles=[], slot=slot.model_dump(mode="json") if slot else None))


def escalation(facts, code):
    return work(facts, "escalate_to_owner", reason_code=code)


def choose(facts, purpose, moves, *, fallback=EscalationReason.NEEDS_REVIEW):
    return Choose(purpose, tuple(Option(f"option_{i}", move) for i, move in
                                 enumerate([*moves, escalation(facts, fallback)], 1)), fallback)


def timer(facts, wait, now):
    return work(facts, "set_timer", delay_seconds=ceil((wait.until - now).total_seconds()),
                timer_reason=wait.reason)


def mail_step(facts, proposal, now):
    args = proposal.arguments
    release = now + facts.hold
    limits = facts.limits.value
    tenant_quiet = args.get("recipient_role") == "tenant" and facts.urgency.value == "non_emergency"
    if tenant_quiet:
        release = quiet_release(release, limits)
    next_release = mail_capacity_release(facts.history, {"vendor_id": facts.vendor_id},
                                         release, limits, tenant_quiet=tenant_quiet)
    if next_release > release:
        return Wait("mail_capacity", next_release - facts.hold)
    return Auto(proposal)


def sent(facts, *, action=None, template=None, recipient=None):
    return [item for item in facts.history if item["status"] == "sent"
            and (action is None or item["action"] == action)
            and (template is None or item["payload"].get("template") == template)
            and (recipient is None or item["payload"].get("recipient_id") == recipient)]


def last_at(items):
    return datetime.fromisoformat(items[-1]["at"])


def after_notice(facts, reason):
    if facts.tenant_id and not sent(facts, template="update"):
        return choose(facts, "tenant_update", [message("tenant", facts.tenant_id, "update")],
                      fallback=reason)
    return Escalate(reason)


def triaged(facts, now):
    if facts.needs_details.value:
        pending = facts.pending_timers.get("tenant_response")
        if pending and now < pending:
            return Wait("tenant_response", pending)
        reminders = sent(facts, template="remind_details")
        requests = reminders or sent(facts, template="request_details")
        if requests:
            due = last_at(requests) + timedelta(seconds=facts.limits.value.clarification_response_seconds)
            if now < due:
                return Wait("tenant_response", due)
            if reminders:
                return Escalate(EscalationReason.MISSING_INFORMATION)
        template = "remind_details" if requests else "request_details"
        return mail_step(facts, message("tenant", facts.tenant_id, template), now)
    if not sent(facts, template="acknowledgement") and not any(
            item["payload"].get("template") == "acknowledgement" for item in facts.history):
        return mail_step(facts, message("tenant", facts.tenant_id, "acknowledgement"), now)
    if not facts.vendor_preferences:
        return Escalate(EscalationReason.NO_VENDOR)
    return dispatch(facts, facts.vendor_preferences[0], now)


def dispatch(facts, vendor, now):
    return mail_step(facts, work(facts, "dispatch_vendor", vendor_id=vendor,
                                not_to_exceed_cents=facts.limits.value.cap(facts.urgency.value)), now)


def vendor_silent(facts, now):
    vendor = facts.vendor_id
    followups = sent(facts, template="follow_up", recipient=vendor)
    dispatches = [item for item in sent(facts, action="dispatch_vendor")
                  if item["payload"]["vendor_id"] == vendor]
    contacts = followups or dispatches
    if not contacts:
        return Escalate(EscalationReason.MISSING_INFORMATION)
    due = last_at(contacts) + timedelta(seconds=facts.limits.value.vendor_response_seconds)
    if now < due:
        return Wait("vendor_response", due)
    if len(followups) < facts.limits.value.vendor_follow_up_cap:
        return mail_step(facts, message("vendor", vendor, "follow_up"), now)
    tried = {item["payload"]["vendor_id"] for item in sent(facts, action="dispatch_vendor")}
    backup = next((candidate for candidate in facts.vendor_preferences if candidate not in tried), None)
    return dispatch(facts, backup, now) if backup else after_notice(facts, EscalationReason.NO_VENDOR)


def scheduling(facts, now):
    if not facts.owns_booking:
        return Escalate(EscalationReason.NEEDS_REVIEW)
    price = facts.quote.amount_cents.value
    if price and facts.bookable_slots:
        moves = [work(facts, "book_visit", slot=slot.model_dump(mode="json"))
                 for slot in facts.bookable_slots]
        return Auto(moves[0]) if len(moves) == 1 else choose(facts, "book_visit", moves)

    request = facts.slot_request
    if request and not request["replied"]:
        due = min(request["slot"].start, request["sent_at"] + timedelta(
            seconds=facts.limits.value.clarification_response_seconds))
        if now < due:
            return Wait("tenant_response", due)
        return after_notice(facts, EscalationReason.MISSING_INFORMATION)

    if price and facts.confirmable_slots:
        moves = [message("tenant", facts.tenant_id, "confirm_slot", slot=slot)
                 for slot in facts.confirmable_slots]
        first = mail_step(facts, moves[0], now)
        if isinstance(first, Wait) or len(moves) == 1:
            return first
        return choose(facts, "confirm_slot", moves)

    proposals = [item for item in since_booking(facts.history) if item["status"] == "sent"
                 and item["action"] == "propose_times"
                 and item["payload"].get("vendor_id", facts.vendor_id) == facts.vendor_id]
    if facts.vendor_proposal_slots and not proposals:
        moves = [work(facts, "propose_times", slots=[slot.model_dump(mode="json")])
                 for slot in facts.vendor_proposal_slots]
        first = mail_step(facts, moves[0], now)
        if isinstance(first, Wait) or len(moves) == 1:
            return first
        return choose(facts, "propose_times", moves)
    if proposals:
        due = last_at(proposals) + timedelta(seconds=facts.limits.value.vendor_response_seconds)
        if now < due:
            return Wait("vendor_response", due)
    return after_notice(facts, EscalationReason.MISSING_INFORMATION)


def conflict_query(facts, now):
    if not facts.vendor_id:
        return Escalate(EscalationReason.CONFLICTING_FACTS)
    queried = sent(facts, template="vendor_query", recipient=facts.vendor_id)
    if facts.invoice_since and not any(conflict.value == "quote_over_cap" for conflict in facts.conflicts):
        # A query about an earlier quote does not count against an invoice conflict.
        queried = [item for item in queried if last_at([item]) >= facts.invoice_since]
    if queried:
        due = last_at(queried) + timedelta(seconds=facts.limits.value.vendor_response_seconds)
        if now < due:
            return Wait("vendor_response", due)
        return Escalate(EscalationReason.CONFLICTING_FACTS)
    if any(conflict.value == "invoice_bank_details" for conflict in facts.conflicts):
        return Escalate(EscalationReason.CONFLICTING_FACTS)
    return choose(facts, "vendor_conflict", [message("vendor", facts.vendor_id, "vendor_query")],
                  fallback=EscalationReason.CONFLICTING_FACTS)


def after_booking(facts, state, now):
    if facts.booking:
        suffix = "reschedule_confirmation" if facts.booking_revision > 1 else "confirmation"
        history = since_booking(facts.history)
        for role, recipient in (("vendor", facts.vendor_id), ("tenant", facts.tenant_id)):
            template = f"{role}_{suffix}"
            if not any(item["status"] == "sent" and item["payload"].get("template") == template
                       for item in history):
                return mail_step(facts, message(role, recipient, template), now)
    if state == State.INVOICED:
        invoice = next((item for item in facts.invoices if item.status == "verified"), None)
        if not invoice:
            return Escalate(EscalationReason.NEEDS_REVIEW)
        return Auto(Proposal("create_pending_payment", dict(reason="Verified invoice.",
                                                            invoice_id=invoice.id)))
    payments = sent(facts, action="create_pending_payment")
    if payments:
        due = last_at(payments) + timedelta(seconds=facts.limits.value.invoice_review_seconds)
        if state == State.PENDING_PAYMENT and now < due:
            return Wait("invoice", due)
        return mail_step(facts, work(facts, "close_work_order"), now)
    if state == State.HELD:
        code = EscalationReason.CONFLICTING_FACTS if facts.conflicts else EscalationReason.NEEDS_REVIEW
        return Escalate(code)
    if facts.booking:
        due = facts.booking.end + timedelta(seconds=facts.limits.value.visit_completion_grace_seconds)
        if now < due:
            return Wait("visit_completion", due)
    return Escalate(EscalationReason.MISSING_INFORMATION)


def next_step(facts: OrderFacts, state: State, now: datetime) -> Step | None:
    if state in TERMINAL:
        return None
    queued = [item for item in facts.history if item["status"] != "sent" and
              item["action"] != "system_mail" and item["payload"].get("template") != "acknowledgement"]
    if facts.urgency.value == "immediate_emergency":
        if sent(facts, template="life_safety"):
            return Escalate(EscalationReason.NEEDS_REVIEW)
        if not queued:
            return mail_step(facts, message("tenant", facts.tenant_id, "life_safety"), now)
    if queued:
        return Wait("outbox_release", min(datetime.fromisoformat(item["at"]) for item in queued))
    if facts.duplicate_reports:
        report = facts.duplicate_reports[0]
        moves = [work(facts, "resolve_duplicate", input_id=report.input_id, decision="link",
                      target_order=candidate.id) for candidate in report.candidates]
        separate = work(facts, "resolve_duplicate", input_id=report.input_id,
                        decision="separate", target_order=None)
        return choose(facts, "duplicate", [*moves, separate]) if moves else Auto(separate)
    if facts.conflicts and state != State.HELD:
        if any(conflict.value in {"invoice_amount", "invoice_total_mismatch", "invoice_unit_mismatch",
                                  "quote_over_cap"} for conflict in facts.conflicts):
            return conflict_query(facts, now)
        return Escalate(EscalationReason.CONFLICTING_FACTS)
    if state == State.TRIAGED:
        return triaged(facts, now)
    if state == State.DISPATCHED:
        if not facts.quote.amount_cents.value:
            return vendor_silent(facts, now)
        return scheduling(facts, now)
    if state == State.SCHEDULED and facts.needs_reschedule:
        return scheduling(facts, now)
    if state == State.HELD and not sent(facts, action="create_pending_payment"):
        if any(conflict.value in {"invoice_amount", "invoice_total_mismatch", "invoice_unit_mismatch",
                                  "quote_over_cap"} for conflict in facts.conflicts):
            return conflict_query(facts, now)
        code = EscalationReason.CONFLICTING_FACTS if facts.conflicts else EscalationReason.NEEDS_REVIEW
        return Escalate(code)
    return after_booking(facts, state, now)
