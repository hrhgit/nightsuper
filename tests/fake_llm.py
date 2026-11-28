import json
from collections import deque

from nightsuper.llm import ModelResult


class FakeModel:
    def __init__(self, *outputs):
        self.outputs = deque(outputs)
        self.requests = []

    async def request(self, role, **params):
        self.requests.append((role, params))
        output = self.outputs.popleft()
        return output if isinstance(output, ModelResult) else ModelResult(text=json.dumps(output))
