"""Action schemas shared by the workflow, policy and replay."""
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import ValidationError, WithJsonSchema

from .orders import EscalationReason
from .reader import Window
from .world import Spec


class Action(Spec):
    reason: str


class WorkAction(Action):
    work_order: str


class Message(Action):
    recipient_role: Literal["owner", "tenant", "vendor"]
    recipient_id: str
    template: Literal["acknowledgement", "follow_up", "vendor_confirmation",
                      "vendor_query",
                      "tenant_confirmation", "vendor_reschedule_confirmation",
                      "tenant_reschedule_confirmation", "life_safety", "update", "confirm_slot",
                      "request_details", "remind_details"]
    body: str | None
    handles: list[str]
    slot: Annotated[Window | None, WithJsonSchema(
        {**Window.model_json_schema(), "type": ["object", "null"]}
    )]


class Dispatch(WorkAction):
    vendor_id: str
    not_to_exceed_cents: int
    body: str | None = None


class ProposeTimes(WorkAction):
    slots: list[Window]


class BookVisit(WorkAction):
    slot: Window


class SetTimer(WorkAction):
    delay_seconds: int
    timer_reason: Literal["vendor_response", "visit_completion", "invoice", "tenant_response", "mail_capacity"]


class Escalate(WorkAction):
    reason_code: EscalationReason


class Payment(Action):
    invoice_id: str


class ResolveDuplicate(WorkAction):
    input_id: int
    decision: Literal["link", "separate"]
    target_order: str | None


ACTIONS = {
    "resolve_duplicate": ResolveDuplicate,
    "message": Message,
    "dispatch_vendor": Dispatch,
    "propose_times": ProposeTimes,
    "book_visit": BookVisit,
    "set_timer": SetTimer,
    "escalate_to_owner": Escalate,
    "create_pending_payment": Payment,
    "close_work_order": WorkAction,
}


@dataclass(frozen=True)
class Proposal:
    name: str
    arguments: dict


def parse_action(proposal: Proposal) -> Action | None:
    if proposal.name not in ACTIONS:
        return None
    try:
        args = {"slot": None, **proposal.arguments} if proposal.name == "message" else proposal.arguments
        return ACTIONS[proposal.name].model_validate(args)
    except ValidationError:
        return None
