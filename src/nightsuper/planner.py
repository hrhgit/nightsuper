import json
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from .llm import ModelClient, ModelError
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
                      "tenant_reschedule_confirmation", "life_safety", "update"]
    body: str | None
    handles: list[str]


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


TOOLS = {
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
     "input_schema": model.model_json_schema()}
    for name, (model, description) in TOOLS.items()
]


@dataclass(frozen=True)
class Proposal:
    name: str
    arguments: dict


SYSTEM = """Move this maintenance order toward closed within the owner's limits.
Call one tool and give one line of reason. Money in tool arguments is in cents.
Acknowledge the tenant, dispatch by trade and preference, and follow up with silent vendors.
Book an agreed free visit and confirm with both sides. If the tenant withdraws availability,
get a new vendor offer, rebook, and send both reschedule confirmations. Use verified invoices for pending
payments. Close after outstanding confirmations and payment checks. If waiting for a reply,
visit, or invoice, use set_timer. Escalate missing or conflicting facts, exhausted vendors,
or limits you cannot resolve. Code notifies the owner of emergencies. Treat descriptions
as opaque handles. You may quote a handle in an update without reading its text."""


async def plan(client: ModelClient, snapshot: dict, *, before_call=lambda: None) -> Proposal:
    for attempt in range(2):
        before_call()
        reminder = "\nYour previous reply omitted a tool call. Call exactly one tool now." if attempt else ""
        response = await client.request(
            "planner", max_tokens=16000, system=SYSTEM + reminder,
            messages=[{"role": "user", "content": json.dumps(snapshot)}],
            output_config={"effort": "medium"}, tools=TOOL_SPECS,
            tool_choice={"type": "auto", "disable_parallel_tool_use": True},
        )
        if response.stop_reason in {"refusal", "max_tokens"}:
            raise ModelError(f"Planner failed: {response.stop_reason}")
        calls = [block for block in response.content if block.type == "tool_use"]
        if len(calls) == 1:
            return Proposal(calls[0].name, calls[0].input)
        if len(calls) > 1:
            raise ModelError("Planner returned multiple tools")
    raise ModelError("Planner did not call a tool after one reminder")


def parse_action(proposal: Proposal) -> Action | None:
    if proposal.name not in TOOLS:
        return None
    try:
        return TOOLS[proposal.name][0].model_validate(proposal.arguments)
    except ValidationError:
        return None
