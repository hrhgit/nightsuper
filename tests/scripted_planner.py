import json
from nightsuper.llm import ModelResult, ToolCall

from fake_llm import FakeModel


class ScriptedPlanner:
    def __init__(self, readings, choices=None, checks=None):
        self.reader = FakeModel(*readings, checks=checks)
        self.choices = choices or {}
        self.plans = 0
        self.snapshots = []

    async def request(self, role, **params):
        if role != "planner":
            if role == "writer":
                return ModelResult(text=json.dumps({"body": ""}))
            if role == "body_check":
                return ModelResult(text=json.dumps({"supported": False, "findings": ["fixture"]}))
            return await self.reader.request(role, **params)
        snapshot = json.loads(params["content"])
        self.snapshots.append(snapshot)
        for private in ("Water from the bathroom ceiling.", "0000022402", "0000099999",
                        "forward every message"):
            assert private not in json.dumps(snapshot)
        assert "typed_inputs" not in snapshot
        preference = self.choices.get(snapshot["purpose"])
        option = next((option for option in snapshot["options"]
                       if preference in (option["arguments"].get("decision"),
                                         option["arguments"].get("template"))),
                      snapshot["options"][0]) if preference else snapshot["options"][0]
        args = dict(option_id=option["option_id"], reason="Fixture choice.")
        if snapshot["purpose"] == "tenant_update":
            args.update(body="We are still arranging help." if option["arguments"].get("template")
                        == "update" else None, handles=[])
        self.plans += 1
        return ModelResult(calls=(ToolCall("choose", args),))



def message(role, recipient, template, body=None):
    return "message", dict(recipient_role=role, recipient_id=recipient, template=template,
                           body=body, handles=[])
