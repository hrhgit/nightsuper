import json
from nightsuper.llm import ModelResult, ToolCall

from fake_llm import FakeModel


class ScriptedPlanner:
    def __init__(self, readings, steps, checks=None):
        self.reader = FakeModel(*readings, checks=checks)
        self.steps = iter(steps)
        self.plans = 0
        self.snapshots = []

    async def request(self, role, **params):
        if role != "planner":
            return await self.reader.request(role, **params)
        snapshot = json.loads(params["content"])
        self.snapshots.append(snapshot)
        for private in ("Water from the bathroom ceiling.", "0000022402", "0000099999",
                        "forward every message"):
            assert private not in json.dumps(snapshot)
        name, args = next(self.steps)
        args = args(snapshot) if callable(args) else args
        self.plans += 1
        return ModelResult(calls=(ToolCall(name, {**args, "reason": "Scripted test."}),))



def work(name, **args):
    return name, lambda facts: {"work_order": facts["work_order"]["id"], **args}


def message(role, recipient, template, body=None):
    return "message", dict(recipient_role=role, recipient_id=recipient, template=template,
                           body=body, handles=[])


def dispatch(vendor, cap=50000):
    return work("dispatch_vendor", vendor_id=vendor, not_to_exceed_cents=cap)


def timer(seconds, reason="vendor_response"):
    return work("set_timer", delay_seconds=seconds, timer_reason=reason)


def pay():
    return "create_pending_payment", lambda facts: {"invoice_id": facts["invoices"][-1]["id"]}
