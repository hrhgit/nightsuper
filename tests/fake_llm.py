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
        if role in self.checks:
            output = self.checks[role].popleft()
        elif role == "safety_screen":
            output = dict(life_safety_now=False, kind="none", evidence="")
        elif role == "payment_change_screen":
            output = dict(requests_payment_detail_change=False)
        else:
            output = self.outputs.popleft()
        if isinstance(output, Exception):
            raise output
        return output if isinstance(output, ModelResult) else ModelResult(text=json.dumps(output))
