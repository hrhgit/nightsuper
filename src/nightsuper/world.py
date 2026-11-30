import json
import re
from datetime import UTC, datetime, timedelta
from heapq import heappop, heappush
from itertools import count
from pathlib import Path
from typing import Literal

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


def read_yaml(path: Path):
    return yaml.safe_load(path.read_text())


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Contact(Spec):
    id: str
    name: str
    email: str
    role: Literal["owner", "tenant", "vendor"]
    unit: str | None = None
    trade: str | None = None
    bank_hash: str | None = None
    bank_last4: str | None = None

    @model_validator(mode="after")
    def check_address(self):
        local, separator, domain = self.email.partition("@")
        if not local or not separator or not domain.endswith(".test") or "@" in domain:
            raise ValueError("contacts must use .test addresses")
        return self


class DocumentTask(Spec):
    issue_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    repository: Path
    document: str
    original_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def check_target(self):
        parts = self.document.split("/")
        if (not self.repository.is_absolute() or len(parts) < 2 or parts[0] != "docs"
                or any(not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part) for part in parts)
                or not self.document.endswith(".md")):
            raise ValueError("A document task requires an absolute checkout and a Markdown file under docs/")
        return self


class Property(Spec):
    name: str
    units: list[str]
    inbox: str
    contacts: list[Contact]
    trusted_company_domains: list[str] = Field(default_factory=list)
    document_tasks: list[DocumentTask] = Field(default_factory=list)
    owner_calendar_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]+$")

    @model_validator(mode="after")
    def check_domains(self):
        for domain in self.trusted_company_domains:
            if not re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}", domain):
                raise ValueError("Trusted company domains must be exact DNS names")
        return self

    def contact(self, contact_id: str) -> Contact:
        return next(contact for contact in self.contacts if contact.id == contact_id)


class SimClock:
    def __init__(self, start: datetime):
        self.now = start.astimezone(UTC)
        self._scheduled = []
        self._sequence = count()

    def schedule(self, when: datetime, item) -> None:
        heappush(self._scheduled, (when.astimezone(UTC), next(self._sequence), item))

    @property
    def next_due(self) -> datetime | None:
        return self._scheduled[0][0] if self._scheduled else None

    def ready(self):
        while self._scheduled and self._scheduled[0][0] <= self.now:
            yield heappop(self._scheduled)[2]

    def jump(self, *other_due: datetime | None) -> bool:
        dates = [time for time in (self.next_due, *other_due) if time is not None]
        if not dates:
            return False
        self.now = max(self.now, min(dates))
        return True


class Trigger(Spec):
    template: str
    recipient: str


class Delivery(Spec):
    id: str
    sender: str
    subject: str
    text: str
    at: AwareDatetime | None = None
    after_seconds: int | None = None
    after_visit_seconds: int | None = None
    trigger: Trigger | None = None
    via: Literal["drop", "mail"]
    invoice_lines: list[str] | None = None
    hidden_line: str | None = None
    fixture: str | None = None
    confirmation: Literal["confirms", "declines", "silent"] | None = None

    @model_validator(mode="after")
    def validate_schedule(self):
        if sum(value is not None for value in (self.at, self.after_seconds, self.after_visit_seconds)) != 1:
            raise ValueError("delivery requires one schedule")
        if self.after_seconds is not None and (self.trigger is None or self.after_seconds < 0):
            raise ValueError("relative delay requires an outbound trigger")
        if self.after_visit_seconds is not None and (
                self.after_visit_seconds < 0 or self.trigger is None or
                self.trigger.template not in {"vendor_confirmation", "vendor_reschedule_confirmation"}):
            raise ValueError("visit-relative delay requires a vendor confirmation")
        if self.via != "mail" and self.invoice_lines is not None:
            raise ValueError("invoice attachments require mail")
        if self.confirmation and (self.via != "mail" or not self.trigger
                                  or self.trigger.template != "confirm_slot"):
            raise ValueError("confirmation behavior requires a confirm_slot mail trigger")
        return self


class Scenario(Spec):
    id: str
    starts_at: AwareDatetime
    deliveries: list[Delivery]

    @model_validator(mode="after")
    def validate_deliveries(self):
        if len({delivery.id for delivery in self.deliveries}) != len(self.deliveries):
            raise ValueError("delivery IDs must be unique")
        if any(delivery.at < self.starts_at for delivery in self.deliveries if delivery.at):
            raise ValueError("delivery precedes start")
        return self


def load_scenario(folder: Path, scenario_id: str, property_: Property) -> Scenario:
    available = {path.stem: path for path in folder.glob("*.yml")}
    if scenario_id not in available:
        raise ValueError(f"Unknown scenario {scenario_id!r}. Available: {', '.join(sorted(available))}")
    path = available[scenario_id]
    scenario = Scenario.model_validate(read_yaml(path))
    if scenario.id != scenario_id:
        raise ValueError("scenario ID does not match filename")
    known = {contact.id for contact in property_.contacts}
    for delivery in scenario.deliveries:
        if delivery.sender not in known or (delivery.trigger and delivery.trigger.recipient not in known):
            raise ValueError("scenario uses an unknown contact")
    return scenario


class Script:
    def __init__(self, scenario: Scenario, clock: SimClock):
        self.clock = clock
        self.scenario = scenario
        self.remaining = [delivery for delivery in scenario.deliveries if delivery.trigger]
        for delivery in scenario.deliveries:
            if delivery.trigger is None:
                clock.schedule(delivery.at, (delivery, None))

    def save(self) -> str:
        return json.dumps({
            "remaining": [delivery.id for delivery in self.remaining],
            "scheduled": [(at.isoformat(), delivery.id, reference)
                          for at, _, (delivery, reference) in sorted(self.clock._scheduled)],
        })

    def restore(self, saved: str) -> None:
        state = json.loads(saved)
        deliveries = {delivery.id: delivery for delivery in self.scenario.deliveries}
        self.remaining = [deliveries[identifier] for identifier in state["remaining"]]
        self.clock._scheduled.clear()
        for at, identifier, reference in state["scheduled"]:
            self.clock.schedule(datetime.fromisoformat(at), (deliveries[identifier], reference))

    def sent(self, template: str, recipient: str, work_order: str, outbound_id: str | None = None,
             *, visit_end: datetime | None = None) -> None:
        for delivery in self.remaining.copy():
            if delivery.trigger != Trigger(template=template, recipient=recipient):
                continue
            self.remaining.remove(delivery)
            if delivery.after_visit_seconds is not None:
                if visit_end is None:
                    raise ValueError("visit-relative delivery needs a booked end time")
                due = max(self.clock.now, visit_end + timedelta(seconds=delivery.after_visit_seconds))
            else:
                due = delivery.at or self.clock.now + timedelta(seconds=delivery.after_seconds)
            if delivery.confirmation == "silent":
                continue
            reference = (f"{work_order} [slot:{outbound_id}]" if delivery.confirmation else work_order)
            self.clock.schedule(due, (delivery, reference))
