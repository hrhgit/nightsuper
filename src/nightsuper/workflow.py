import json
from datetime import UTC, datetime
from pathlib import Path

from .audit import PROPERTY_TZ
from .orders import Orders, State, TERMINAL
from .reader import Window
from .world import Property, read_yaml

RESPONSE_SECONDS = 20 * 60


class Workflow:
    def __init__(self, orders: Orders, property_: Property, limits, calendar, hold):
        self.orders = orders
        self.db = orders.db
        self.property = property_
        self.limits = limits
        self.calendar = calendar
        self.hold = int(hold.total_seconds())

    def tenant(self, order):
        return next(contact for contact in self.property.contacts
                    if contact.role == "tenant" and contact.unit == order["unit"])

    def snapshot(self, order, now, *, drained: bool, denial=None):
        order_id = order["id"]
        fields = self.orders.inputs(order_id)
        history = self.orders.sent(order_id)
        invoices = list(self.db.execute(
            "SELECT id, amount_cents, status, hold_reason FROM invoices WHERE work_order = ?",
            (order_id,),
        ))
        next_actions = self.next_actions(order, fields, history, invoices, now, drained=drained)
        # History excludes untrusted descriptions and any text used to render outgoing mail.
        safe_history = [
            {key: item[key] for key in ("action", "at", "template", "recipient_id",
                                       "vendor_id", "invoice_id", "amount_cents", "slot")
             if key in item}
            for item in history
        ]
        return dict(
            work_order=dict(order), property=self.property.name,
            now=now.astimezone(PROPERTY_TZ).isoformat(), typed_inputs=fields,
            history=safe_history, invoices=[dict(invoice) for invoice in invoices],
            contacts=[contact.model_dump(include={"id", "name", "role", "trade", "unit"})
                      for contact in self.property.contacts],
            limits=self.limits.model_dump(), next_actions=next_actions, last_denial=denial,
        )

    @staticmethod
    def _message(contact, template):
        return dict(name="message", arguments=dict(
            recipient_role=contact.role, recipient_id=contact.id,
            template=template, body=None, handles=[],
        ))

    def next_actions(self, order, fields, history, invoices, now, *, drained: bool):
        state = State(order["state"])
        if state in TERMINAL:
            return []
        order_id = order["id"]
        actions = []

        def add(name, **arguments):
            actions.append(dict(name=name, arguments=arguments))

        def work(name, **arguments):
            add(name, work_order=order_id, **arguments)

        def escalate(reason_code):
            work("escalate_to_owner", reason_code=reason_code)

        if state == State.HELD:
            if any(invoice["status"] == "pending" for invoice in invoices):
                work("close_work_order")
            else:
                escalate("conflicting_facts")
            return actions

        templates_sent = {item.get("template") for item in history}
        tenant = self.tenant(order)
        if state in {State.TRIAGED, State.DISPATCHED}:
            if order["urgency"] == "immediate_emergency" and "life_safety" not in templates_sent:
                return [self._message(tenant, "life_safety")]
            if "acknowledgement" not in templates_sent:
                actions.append(self._message(tenant, "acknowledgement"))

        dispatched = [item for item in history if item["action"] == "dispatch_vendor"]
        tried = {item["vendor_id"] for item in dispatched}
        vendors = [contact for contact in self.property.contacts
                   if contact.role == "vendor" and contact.trade == order["category"]
                   and contact.id not in tried]

        def dispatch_next():
            if vendors:
                work("dispatch_vendor", vendor_id=vendors[0].id,
                     not_to_exceed_cents=self.limits.cap(order["urgency"]))
            else:
                escalate("no_vendor")

        if state == State.TRIAGED:
            if fields[-1]["needs_clarification"] and order["urgency"] == "non_emergency":
                escalate("missing_information")
            else:
                dispatch_next()

        if state == State.DISPATCHED:
            vendor = self.property.contact(order["vendor_id"])
            tenant_windows = [Window.model_validate(slot) for field in fields
                              if field["sender_id"] == tenant.id for slot in field["time_windows"]]
            offer = next((field for field in reversed(fields)
                          if field["sender_id"] == vendor.id
                          and field["message_kind"] in {"quote", "vendor_reply"}), None)
            if offer is not None:
                if not order["quote_cents"] or order["quote_cents"] > order["cap_cents"]:
                    escalate("conflicting_facts")
                    return actions
                self.calendar.prepare()
                for data in offer["time_windows"]:
                    slot = Window.model_validate(data)
                    if (slot.start >= now
                            and any(window.start <= slot.start and slot.end <= window.end
                                    for window in tenant_windows)
                            and self.calendar.is_free(slot.start, slot.end)):
                        work("book_visit", slot=slot.model_dump(mode="json"))
                if not any(action["name"] == "book_visit" for action in actions):
                    free = [slot for slot in tenant_windows if slot.start >= now
                            and self.calendar.is_free(slot.start, slot.end)]
                    if free and "propose_times" not in templates_sent:
                        work("propose_times", slots=[slot.model_dump(mode="json") for slot in free[:3]])
                    else:
                        escalate("conflicting_facts")
                return actions

            followups = [item for item in history
                         if item.get("template") == "follow_up" and item.get("recipient_id") == vendor.id]
            last_sent = datetime.fromisoformat((followups or dispatched)[-1]["at"])
            due = last_sent.timestamp() + max(0, RESPONSE_SECONDS - self.hold)
            timer = self.db.execute("""
                SELECT 1 FROM timers WHERE work_order = ? AND NOT fired AND reason='vendor_response'
            """, (order_id,)).fetchone()
            if not timer:
                if now.timestamp() < due:
                    work("set_timer", delay_seconds=int(due - now.timestamp()),
                         timer_reason="vendor_response")
                elif len(followups) < 2:
                    actions.append(self._message(vendor, "follow_up"))
                else:
                    dispatch_next()

        if state == State.SCHEDULED:
            if "vendor_confirmation" not in templates_sent:
                actions.append(self._message(self.property.contact(order["vendor_id"]),
                                             "vendor_confirmation"))
            if "tenant_confirmation" not in templates_sent:
                actions.append(self._message(tenant, "tenant_confirmation"))

        if state == State.INVOICED:
            for invoice in invoices:
                if invoice["status"] == "verified":
                    add("create_pending_payment", invoice_id=invoice["id"])

        if state == State.PENDING_PAYMENT and drained:
            work("close_work_order")

        return actions

    @staticmethod
    def matches(action_name, action, options):
        proposed = action.model_dump(mode="json", exclude={"reason"})

        def normalized(value):
            if isinstance(value, dict):
                return {key: normalized(item) for key, item in value.items()}
            if isinstance(value, list):
                return [normalized(item) for item in value]
            if isinstance(value, str) and "T" in value:
                try:
                    return datetime.fromisoformat(value).astimezone(UTC).isoformat()
                except ValueError:
                    pass
            return value

        return any(option["name"] == action_name
                   and normalized(option["arguments"]) == normalized(proposed) for option in options)
