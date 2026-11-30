import json
from datetime import datetime
from sqlite3 import Connection

from .confirmation import latest_request, request_slot
from .reader import Window


def tenant_availability(db, order, *, as_of=None):
    for row in db.execute("""
        SELECT inputs.id, fields FROM inputs JOIN contacts ON sender_id=contacts.id
        WHERE work_order=? AND role='tenant' AND unit=? AND fields IS NOT NULL
        AND (? IS NULL OR julianday(received_at)<=julianday(?)) ORDER BY inputs.id DESC
    """, (order["id"], order["unit"], as_of, as_of)):
        field = json.loads(row["fields"])
        if field["message_kind"] == "availability" or (
                field["message_kind"] in {"repair_request", "slot_reply"} and field["time_windows"]):
            return row["id"], [
                Window.model_validate(slot) for slot in field.get("corroborated_tenant_windows", [])
            ], [
                Window.model_validate(slot) for slot in field.get("unconfirmed_tenant_windows",
                                                                   field["time_windows"])
            ]
    return None, [], []


def visit_windows(db: Connection, order, *, as_of=None) -> tuple[list[Window], list[Window]]:
    basis, tenant, _ = tenant_availability(db, order, as_of=as_of)
    request = latest_request(db, order["id"], basis, as_of=as_of)
    if request and request["accepted"]:
        tenant.append(request_slot(request))
    return tenant, [Window.model_validate(slot) for slot in vendor_offer(db, order)[1].get("verified_vendor_windows", [])]


def vendor_offer(db, order):
    return next(((row["id"], field) for row in db.execute("""
        SELECT id,fields FROM inputs WHERE work_order=? AND sender_id=? AND fields IS NOT NULL
        ORDER BY id DESC
    """, (order["id"], order["vendor_id"])) if
        (field := json.loads(row["fields"]))["message_kind"] in {"quote", "vendor_reply"}), (None, {}))

def contains(windows: list[Window], slot: Window) -> bool:
    return any(window.start <= slot.start and slot.end <= window.end for window in windows)


def needs_reschedule(order, tenant_windows) -> bool:
    if not order["slot_start"] or not order["slot_end"]:
        return False
    booked = Window(start=order["slot_start"], end=order["slot_end"])
    return not contains(tenant_windows, booked)


def booking_withdrawn(db, order, now, windows):
    end = order["slot_end"]
    if end and now >= datetime.fromisoformat(end):
        windows, _ = visit_windows(db, order, as_of=end)
    return needs_reschedule(order, windows)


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


def vendor_queries(db, order, history, *, quote_conflict: bool) -> list[dict]:
    """Vendor queries about the current conflict: one for the quote, then one for the invoices."""
    queries = [item for item in history if item["action"] == "message"
               and item["payload"].get("template") == "vendor_query"]
    if quote_conflict:
        return queries
    first = db.execute("""
        SELECT min(inputs.received_at) FROM invoices JOIN inputs ON inputs.id=invoices.input_id
        WHERE invoices.work_order=?
    """, (order["id"],)).fetchone()[0]
    if first is None:
        return queries
    since = datetime.fromisoformat(first)
    return [item for item in queries if datetime.fromisoformat(item["at"]) >= since]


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


def since_booking(history):
    """Versions are ordered by queue order, including actions at the same clock time."""
    return history[next((index + 1 for index in range(len(history) - 1, -1, -1)
                         if history[index]["action"] == "book_visit"
                         and history[index]["status"] == "sent"), 0):]
