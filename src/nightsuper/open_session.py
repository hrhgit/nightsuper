"""Real-time clock and deterministic vendor behavior for a sandbox session."""
from datetime import datetime, time, timedelta
import json
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

from .world import Delivery, Scenario, Script, SimClock, read_yaml


class RealClock(SimClock):
    @property
    def now(self):
        return self.anchor + timedelta(seconds=monotonic() - self.wall)

    @now.setter
    def now(self, value):
        self.anchor = value
        self.wall = monotonic()


class OpenScript(Script):
    def __init__(self, clock, zone):
        super().__init__(Scenario(id="OPEN", starts_at=clock.now, deliveries=[]), clock)
        self.zone = ZoneInfo(zone)
        self.config = read_yaml(Path("config/open_session.yml"))
        self.deliveries = {}

    def save(self):
        return json.dumps(dict(clock=json.loads(super().save()),
                               extra=[delivery.model_dump(mode="json") for delivery in self.deliveries.values()]))

    def restore(self, saved):
        state = json.loads(saved)
        self.scenario.deliveries = [Delivery.model_validate(value) for value in state["extra"]]
        self.deliveries = {item.id: item for item in self.scenario.deliveries}
        super().restore(json.dumps(state["clock"]))

    def sent(self, template, recipient, work_order, outbound_id=None, *, visit_end=None):
        account = self.config["vendor_accounts"].get(recipient)
        if not account or template not in {"dispatch", "vendor_confirmation", "vendor_reschedule_confirmation"}:
            return
        quote = self.config["quote_dollars"]
        if template == "dispatch":
            day = self.clock.now.astimezone(self.zone).date() + timedelta(days=1)
            while day.weekday() >= 5:
                day += timedelta(days=1)
            start = datetime.combine(day, time(9), self.zone)
            text = f"Estimate ${quote}. We can attend {start:%B %d, %Y} from 09:00 to 10:00 local time."
            due = self.clock.now
            fields = dict(subject="Visit offer for {reference}", text=text)
        else:
            due = max(self.clock.now, visit_end + timedelta(minutes=10))
            fields = dict(subject="Repair invoice for {reference}", text="Work is complete. Invoice attached.",
                          invoice_lines=["Work order: {reference}", f"Total due: ${quote}.00",
                                         f"Payee bank account: {account}"])
        delivery = Delivery(id=outbound_id, sender=recipient, via="mail", at=due, **fields)
        self.deliveries[delivery.id] = delivery
        self.clock.schedule(due, (delivery, work_order))
