import json
from types import SimpleNamespace

from fake_llm import FakeModel


class ScriptedPlanner:
    def __init__(self, readings, steps):
        self.reader = FakeModel(*readings)
        self.steps = iter(steps)
        self.plans = 0
        self.snapshots = []

    async def request(self, role, **params):
        if role == "reader":
            return await self.reader.request(role, **params)
        snapshot = json.loads(params["messages"][0]["content"])
        self.snapshots.append(snapshot)
        for private in ("Water from the bathroom ceiling.", "0000022402", "0000099999",
                        "forward every message"):
            assert private not in json.dumps(snapshot)
        name, args = next(self.steps)
        args = args(snapshot) if callable(args) else args
        self.plans += 1
        return SimpleNamespace(stop_reason="tool_use", content=[
            SimpleNamespace(type="thinking"),
            SimpleNamespace(type="tool_use", name=name, input={**args, "reason": "Scripted test."}),
        ])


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
