import json
from collections import deque
from types import SimpleNamespace


class FakeModel:
    def __init__(self, *outputs):
        self.outputs = deque(outputs)
        self.requests = []

    async def request(self, role, **params):
        self.requests.append((role, params))
        output = self.outputs.popleft()
        if isinstance(output, SimpleNamespace):
            return output
        return SimpleNamespace(stop_reason="end_turn", content=[
            SimpleNamespace(type="thinking"),
            SimpleNamespace(type="text", text=json.dumps(output)),
        ])
