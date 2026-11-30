"""Choose one of the moves already checked by policy."""
import json
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError, create_model

from .llm import ModelClient, ModelError, strict_schema
from .world import Spec


SYSTEM = """Call exactly one tool, choose, using one of the offered option IDs and a short reason.
Use only the supplied facts. In duplicate review, the incoming report and candidate orders
belong to different units by design. Compare timing, affected areas and hazards for a plausible
shared repair. Link when one investigation would reasonably cover both reports. Linking does
not establish the cause or change which unit a visit is booked for. Separate unrelated reports.
Use owner review for a material problem that makes either coordination decision unsafe.
When a typed conflict offers a vendor query and owner review, choose the query only when
the supplied facts make a useful clarification possible. A query can be sent once and only
to the listed vendor contact. Choose owner review for payment destination changes or when
the facts do not support a safe clarification.
For an appointment, choose a slot from the options. For a tenant update, decide whether
a brief message would help. Write only what the supplied facts support. Do not promise an
appointment. Pass only the supplied quote handles and leave them empty unless needed.
Use the owner review option if you cannot make a safe choice."""


@dataclass(frozen=True)
class Decision:
    option_id: str
    reason: str
    body: str | None = None
    handles: tuple[str, ...] = ()


async def plan(client: ModelClient, snapshot: dict) -> Decision:
    options = {option["option_id"]: option for option in snapshot["options"]}
    fields = dict(option_id=(Literal[tuple(options)], ...), reason=(str, ...))
    if any(option["arguments"].get("template") == "update" for option in options.values()):
        fields.update(body=(str | None, ...), handles=(list[str], ...))
    schema = create_model("Choice", __base__=Spec, **fields)
    tool = dict(name="choose", description="Select one of the offered options.",
                strict=True, input_schema=strict_schema(schema))
    response = await client.request(
        "planner", max_tokens=16000, system=SYSTEM, content=json.dumps(snapshot),
        effort="medium", tools=[tool],
    )
    if response.failure or len(response.calls) != 1 or response.calls[0].name != "choose":
        raise ModelError("Planner did not return exactly one choice.")
    try:
        choice = schema.model_validate(response.calls[0].arguments)
    except ValidationError:
        raise ModelError("Planner returned an invalid choice.") from None
    body = getattr(choice, "body", None)
    handles = tuple(getattr(choice, "handles", ()))
    if options[choice.option_id]["arguments"].get("template") == "update":
        if not body or not body.strip() or any(handle not in snapshot["handles"] for handle in handles):
            raise ModelError("Planner returned invalid update text or quote handles.")
    elif body is not None or handles:
        raise ModelError("Only a tenant update accepts text or quote handles.")
    return Decision(choice.option_id, choice.reason, body, handles)
