import json
from datetime import datetime, timedelta
from sqlite3 import Connection

from .audit import PROPERTY_TZ
from .confirmation import latest_request, request_slot
from .duplicates import eligible, needs_details, reviews
from .orders import Orders
from .reader import Window


def tenant_availability(db, order):
    for row in db.execute("""
        SELECT inputs.id, fields FROM inputs JOIN contacts ON sender_id=contacts.id
        WHERE work_order=? AND role='tenant' AND unit=? AND fields IS NOT NULL
        ORDER BY inputs.id DESC
    """, (order["id"], order["unit"])):
        field = json.loads(row["fields"])
        if field["message_kind"] == "availability" or (
                field["message_kind"] == "repair_request" and field["time_windows"]):
            return row["id"], [
                Window.model_validate(slot) for slot in field.get("corroborated_tenant_windows", [])
            ], [
                Window.model_validate(slot) for slot in field.get("unconfirmed_tenant_windows",
                                                                   field["time_windows"])
            ]
    return None, [], []


def visit_windows(db: Connection, order) -> tuple[list[Window], list[Window]]:
    basis, tenant, _ = tenant_availability(db, order)
    request = latest_request(db, order["id"], basis)
    if request and request["accepted"]:
        tenant.append(request_slot(request))
    vendor = next((field for row in db.execute("""
        SELECT fields FROM inputs WHERE work_order=? AND sender_id=? AND fields IS NOT NULL
        ORDER BY id DESC
    """, (order["id"], order["vendor_id"])) if
        (field := json.loads(row["fields"]))["message_kind"] in {"quote", "vendor_reply"}), {})
    return tenant, [Window.model_validate(slot) for slot in vendor.get("time_windows", [])]

def contains(windows: list[Window], slot: Window) -> bool:
    return any(window.start <= slot.start and slot.end <= window.end for window in windows)


def needs_reschedule(order, tenant_windows) -> bool:
    if not order["slot_start"] or not order["slot_end"]:
        return False
    booked = Window(start=order["slot_start"], end=order["slot_end"])
    return not contains(tenant_windows, booked)


def owned_event_uid(db, order_id):
    row = db.execute("SELECT uid FROM calendar_events WHERE work_order=?", (order_id,)).fetchone()
    return row["uid"] if row else None


def confirmation_templates(order):
    if order["booking_revision"] > 1:
        return {"vendor_reschedule_confirmation", "tenant_reschedule_confirmation"}
    return {"vendor_confirmation", "tenant_confirmation"}


def outbounds(db: Connection, order_id: str, statuses=("sent",)) -> list[dict]:
    placeholders = ",".join("?" for _ in statuses)
    return [
        dict(id=row["id"], action=row["action"], status=row["status"],
             at=row["release_at"], payload=json.loads(row["payload"]))
        for row in db.execute(
            f"SELECT * FROM outbox WHERE work_order=? AND status IN ({placeholders}) ORDER BY rowid",
            (order_id, *statuses),
        )
    ]


def message_key(item: dict, order) -> tuple[str, str | None] | None:
    name, payload = item["action"], item["payload"]
    if name in {"message", "system_mail"}:
        return payload["template"], payload["recipient_id"]
    if name == "dispatch_vendor":
        return "dispatch", payload["vendor_id"]
    if name == "propose_times":
        return name, order["vendor_id"]
    if name in {"close_work_order", "escalate_to_owner"}:
        return name, None
    return None


def outbound_history(db, order_id: str) -> list[dict]:
    history = []
    for row in db.execute("""
        SELECT kind, data FROM events WHERE work_order=?
        AND kind IN ('tool_result', 'timer_set', 'timer_fired', 'state_changed') ORDER BY id
    """, (order_id,)):
        entry = json.loads(row["data"])
        safe = {key: entry[key] for key in ("sim_time", "action", "state", "reason", "due_at", "error")
                if key in entry}
        safe["event"] = row["kind"]
        if "result" in entry:
            safe["result"] = {key: entry["result"][key]
                              for key in ("recipient_id", "template", "uid", "slot", "invoice_id",
                                          "status", "vendor_id", "amount_cents")
                              if key in entry["result"]}
        history.append(safe)
    return history


def verified_invoice_fields(field: dict) -> dict:
    """Once code has checked an invoice against the booked work, its verdict replaces the
    reader's guesses about what the invoice is for, so the planner cannot second-guess it."""
    safe = {key: value for key, value in field.items() if key != "issue_category"}
    safe["invoice_check"] = "verified_by_code"
    return safe


class Workflow:
    def __init__(self, orders: Orders, property_, limits, calendar, hold_seconds):
        self.orders, self.db = orders, orders.db
        self.property, self.limits, self.calendar = property_, limits, calendar
        self.hold_seconds = hold_seconds

    def snapshot(self, order, now: datetime, *, denial=None):
        order_id = order["id"]
        fields = self.orders.inputs(order_id)
        history = outbounds(self.db, order_id, ("queued", "sent"))
        vendors = []
        for contact in self.property.contacts:
            if contact.role != "vendor" or contact.trade != order["category"]:
                continue
            dispatches = [item for item in history if item["status"] == "sent"
                          and message_key(item, order) == ("dispatch", contact.id)]
            followups = [item for item in history if item["status"] == "sent"
                         and message_key(item, order) == ("follow_up", contact.id)]
            last = followups or dispatches
            last_contact = last[-1]["at"] if last else None
            response_due = (datetime.fromisoformat(last_contact) + timedelta(
                seconds=self.limits.vendor_response_seconds
            )).isoformat() if last_contact else None
            vendors.append(dict(id=contact.id, dispatched=bool(dispatches),
                                follow_ups=len(followups),
                                last_contact_at=last_contact, response_due_at=response_due,
                                replied=any(field["sender_id"] == contact.id for field in fields)))
        tenant, vendor = visit_windows(self.db, order)
        basis, corroborated, unconfirmed = tenant_availability(self.db, order)
        request = latest_request(self.db, order_id, basis)
        confirmed = request_slot(request) if request and request["accepted"] else None
        free, free_unconfirmed = [], []
        reschedule = needs_reschedule(order, tenant)
        skip = owned_event_uid(self.db, order_id) if reschedule else None
        for windows, result in ((tenant, free), (unconfirmed, free_unconfirmed)):
            if windows:
                self.calendar.prepare()
            for window in windows:
                if window.end > now:
                    result.extend(Window(start=start, end=end).model_dump(mode="json")
                                  for start, end in self.calendar.free_windows(
                                      max(now, window.start), window.end, exclude_uid=skip))
        invoice_rows = self.db.execute("""
            SELECT id, input_id, amount_cents, status, hold_reason FROM invoices WHERE work_order=? ORDER BY input_id
        """, (order_id,)).fetchall()
        invoices = [dict(id=row["id"], amount_cents=row["amount_cents"], status=row["status"],
                         hold_reason=row["hold_reason"]) for row in invoice_rows]
        checked = {f"$T{row['input_id']}" for row in invoice_rows if row["status"] in {"verified", "pending"}}
        fields = [verified_invoice_fields(field) if field.get("description") in checked else field
                  for field in fields]
        timers = [dict(row) for row in self.db.execute(
            "SELECT reason, due_at FROM timers WHERE work_order=? AND NOT fired ORDER BY due_at",
            (order_id,),
        )]
        pending = [dict(action=item["action"], at=item["at"], template=item["payload"].get("template"),
                        recipient_id=item["payload"].get("recipient_id"))
                   for item in history if item["status"] == "queued"]
        payment = next((item["at"] for item in history if item["action"] == "create_pending_payment"
                        and item["status"] == "sent"), None)
        review_ends = (datetime.fromisoformat(payment) + timedelta(
            seconds=self.limits.invoice_review_seconds
        )).isoformat() if payment else None
        clarification = [item for item in history if item["status"] == "sent" and
                         item["payload"].get("template") in {"request_details", "remind_details"}]
        clarification_due = ((datetime.fromisoformat(clarification[-1]["at"]) +
                              timedelta(seconds=self.limits.clarification_response_seconds)).isoformat()
                             if clarification else None)
        pending_duplicates = [
            dict(input_id=row["input_id"], unit=row["unit"], category=row["category"],
                 context=json.loads(row["fields"]).get("affected_areas", []),
                 candidates=eligible(self.db, row, now, self.limits.duplicate_window_seconds))
            for row in reviews(self.db, order_id)
        ]
        return dict(
            work_order=dict(order), authority_cap_cents=self.limits.cap(order["urgency"]), property=self.property.name,
            needs_details=needs_details(self.db, order), clarification_due_at=clarification_due,
            clarification_messages=[item["payload"]["template"] for item in clarification],
            pending_duplicate_reports=pending_duplicates,
            now=now.astimezone(PROPERTY_TZ).isoformat(), typed_inputs=fields,
            history=outbound_history(self.db, order_id), pending_outbox=pending,
            invoices=invoices, vendors=vendors, pending_timers=timers,
            contacts=[contact.model_dump(include={"id", "role", "trade", "unit"})
                      for contact in self.property.contacts],
            corroborated_tenant_windows=[item.model_dump(mode="json") for item in corroborated],
            unconfirmed_tenant_windows=[item.model_dump(mode="json") for item in unconfirmed],
            free_unconfirmed_tenant_windows=free_unconfirmed,
            confirmed_tenant_slot=confirmed.model_dump(mode="json") if confirmed else None,
            tenant_slot_request=dict(
                slot=request_slot(request).model_dump(mode="json"), sent_at=request["release_at"],
                status=("confirmed" if confirmed else "declined" if request["reply_input_id"]
                        else "expired" if request_slot(request).start <= now else "awaiting_reply"),
            ) if request else None,
            free_tenant_windows=free, visit_needs_reschedule=reschedule,
            vendor_offered_windows=[item.model_dump(mode="json") for item in vendor],
            pending_payment_at=payment, invoice_review_ends_at=review_ends,
            outbox_hold_seconds=self.hold_seconds,
            limits=self.limits.model_dump(mode="json"), last_denial=denial,
        )
