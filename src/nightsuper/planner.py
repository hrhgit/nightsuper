import json
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import ValidationError, WithJsonSchema

from .llm import ModelClient, ModelError, strict_schema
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


class ProposeTimes(WorkAction):
    slots: list[Window]


class BookVisit(WorkAction):
    slot: Window


class SetTimer(WorkAction):
    delay_seconds: int
    timer_reason: Literal["vendor_response", "visit_completion", "invoice", "tenant_response"]


class Escalate(WorkAction):
    reason_code: Literal["needs_review", "no_vendor", "missing_information", "conflicting_facts"]


class Payment(Action):
    invoice_id: str


class ResolveDuplicate(WorkAction):
    input_id: int
    decision: Literal["link", "separate"]
    target_order: str | None


TOOLS = {
    "resolve_duplicate": (ResolveDuplicate, "Decide whether a pending report belongs to a candidate order."),
    "message": (Message, "Send one message using an approved template and contact ID."),
    "dispatch_vendor": (Dispatch, "Dispatch the next preferred vendor up to the given cents."),
    "propose_times": (ProposeTimes, "Send the active vendor up to three free visit slots."),
    "book_visit": (BookVisit, "Book or replace this order’s visit in a free window agreed by both sides."),
    "set_timer": (SetTimer, "Schedule the stated next check on the simulated clock."),
    "escalate_to_owner": (Escalate, "Ask the owner to review the work order."),
    "create_pending_payment": (Payment, "Create one payment awaiting owner approval."),
    "close_work_order": (WorkAction, "Close the work order and send the owner a summary."),
}
TOOL_SPECS = [
    {"name": name, "description": description, "strict": True,
     "input_schema": strict_schema(model)}
    for name, (model, description) in TOOLS.items()
]


@dataclass(frozen=True)
class Proposal:
    name: str
    arguments: dict


SYSTEM = """Move this maintenance order toward closed within the owner's limits.
Call exactly one tool with a one-line reason. Use contact IDs and whole cents.
For a fixed message template pass body: null and handles: []. Only update takes
custom text or quoted handles. Pass slot: null except for confirm_slot. Use life_safety only for immediate_emergency,
before other tenant messages. Code sends the emergency owner notice.
For immediate_emergency send life_safety first, then escalate immediately. Do not dispatch.
Resolve a pending duplicate before other work. Link compatible reports that describe
one likely incident using location, fixtures, timing, and issue facts. Separate unrelated reports.
Keep scheduling with the source unit.
If needs_details, send request_details. Wait until the clarification deadline with
tenant_response. If still unclear, send remind_details once, wait one more response
period, then escalate. Do not dispatch until the repair is identified.
Acknowledge and dispatch by trade and preference without exceeding the authority cap.
Follow up with a silent vendor when its response window expires, up to its cap.
After its last response window, try an untried vendor. If none remain, update the
tenant without promising a time and escalate with no_vendor.
Book a free vendor-offered slot inside corroborated_tenant_windows or exactly
equal to confirmed_tenant_slot. If the best overlap is unconfirmed, use the
tenant confirm_slot template with that specific free slot, then wait with a
tenant_response timer. Only code can record tenant confirmation. If declined,
consider new availability. If unanswered at the timer, update the tenant without
promising a visit and escalate if scheduling is blocked. A booked slot occupies
the calendar. For a withdrawn slot, seek a new vendor offer before rebooking
and send both reschedule confirmations.
When waiting, set a check-back timer. A follow-up or backup dispatch cannot release
before the response deadline. Account for the outbox hold when setting that timer.
After confirmations, allow at least limits.visit_completion_grace_seconds past
the visit end before escalating a missing invoice. Wait with a timer if time
remains. A held invoice requires owner review. Create payment only for a verified
invoice. Close after sending confirmations and creating the pending payment, once
the invoice review window ends or a held invoice can be included in the summary.
Use the last policy denial to fix the proposal. Check the actual typed fields when
clarification is flagged. A complete offer can be booked if the free slot fits
both parties and the quote is within the cap. Escalate facts or limits you cannot
resolve. You may quote handles without reading them."""


async def plan(client: ModelClient, snapshot: dict, *, before_call=lambda: None) -> Proposal:
    for attempt in range(2):
        before_call()
        reminder = "\nYour previous reply omitted a tool call. Call exactly one tool now." if attempt else ""
        response = await client.request(
            "planner", max_tokens=16000, system=SYSTEM + reminder,
            content=json.dumps(snapshot), effort="medium", tools=TOOL_SPECS,
        )
        if response.failure:
            raise ModelError(f"Planner failed: {response.failure}")
        if len(response.calls) == 1:
            call, = response.calls
            return Proposal(call.name, call.arguments)
        if len(response.calls) > 1:
            raise ModelError("Planner returned multiple tools")
    raise ModelError("Planner did not call a tool after one reminder")


def parse_action(proposal: Proposal) -> Action | None:
    if proposal.name not in TOOLS:
        return None
    try:
        args = {"slot": None, **proposal.arguments} if proposal.name == "message" else proposal.arguments
        return TOOLS[proposal.name][0].model_validate(args)
    except ValidationError:
        return None
