import json
from collections import deque

from nightsuper.llm import ModelResult


class FakeModel:
    def __init__(self, *outputs, checks=None):
        self.outputs = deque(outputs)
        self.requests = []
        self.checks = {role: deque(results) for role, results in (checks or {}).items()}

    async def request(self, role, **params):
        self.requests.append((role, params))
        if self.checks.get(role):
            output = self.checks[role].popleft()
        elif role == "safety_screen":
            output = dict(life_safety_now=False, kind="none", evidence="")
        elif role == "payment_change_screen":
            output = dict(requests_payment_detail_change=False)
        elif role == "filed_reader":
            candidates = json.loads(params["content"]).get("candidates")
            output = (dict(confirmed=[item["id"] for item in candidates]) if candidates is not None else
                      ModelResult(failure="no_filed_reading_fixture"))
        elif role == "vendor_windows":
            output = dict(windows=[dict(id=item["id"], disposition="offered")
                                   for item in json.loads(params["content"])["candidates"]])
        elif role == "tenant_windows":
            from datetime import datetime, time
            from zoneinfo import ZoneInfo

            from nightsuper.availability import parse_windows

            facts = json.loads(params["content"])
            local = datetime.fromisoformat(facts["property_time"]).astimezone(ZoneInfo(facts["time_zone"]))
            windows = parse_windows(facts["input"], local, day_start=time.fromisoformat(facts["day_start"]),
                                    day_end=time.fromisoformat(facts["day_end"]))
            output = dict(time_windows=[window.model_dump(mode="json") for window in windows])
        elif role == "hidden_review":
            output = dict(passages=[dict(id=item["id"], directs_automated_reader=False, evidence="")
                                    for item in json.loads(params["content"])["passages"]])
        elif role == "writer":
            output = self.outputs.popleft() if self.outputs else {"body": ""}
        elif role == "body_check":
            output = {"supported": False, "findings": ["fixture"]}
        else:
            output = self.outputs.popleft()
        if isinstance(output, Exception):
            raise output
        return output if isinstance(output, ModelResult) else ModelResult(text=json.dumps(output))
