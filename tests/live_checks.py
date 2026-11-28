"""Small live probes of the production narrow checks, with no sandbox actions."""
import asyncio
from decimal import Decimal
import json
import os
import sys
from pathlib import Path
from time import monotonic

from nightsuper.budget import BudgetLedger
from nightsuper.confirmation import Confirmation
from nightsuper.confirmation import confirms_reply
from nightsuper.llm import provider_config
from nightsuper.reader_checks import screen_safety
from test_confirmation import MATCHER_CASES, NOW, SLOT
from test_reader import SAFETY_CASES


async def main():
    provider, key = provider_config()
    output = Path("/results")
    started = monotonic()

    def audit(step, **fields):
        if step == "model_usage":
            with (output / "probe-usage.jsonl").open("a") as file:
                file.write(json.dumps(fields) + "\n")

    model = provider(key, audit)
    cap = Decimal(os.environ.get("RUN_BUDGET_USD") or "0.12")
    model.budget = BudgetLedger(cap, cap)

    async def safety(text, kind, _):
        actual, source = await screen_safety(model, text)
        return {"check": "safety_screen", "text": text, "expected": kind,
                "actual": actual, "source": source}

    class ObservedConfirmation:
        result = None

        async def request(self, *args, **kwargs):
            response = await model.request(*args, **kwargs)
            if not response.failure:
                try:
                    self.result = Confirmation.model_validate_json(response.text).model_dump(mode="json")
                except ValueError:
                    self.result = "invalid_schema"
            return response

    async def confirmation(text, expected):
        observed = ObservedConfirmation()
        actual = await confirms_reply(observed, text, SLOT, now=NOW)
        return {"check": "slot_confirmation", "text": text, "expected": expected,
                "actual": actual, "reading": observed.result}

    try:
        # Include routine agreement, quoted history, dates, and alternatives.
        if len(sys.argv) > 1:
            cases = [confirmation(*MATCHER_CASES[int(index)]) for index in sys.argv[1:]]
        else:
            cases = [safety(*row) for row in SAFETY_CASES]
            cases += [confirmation(*MATCHER_CASES[index]) for index in (
                0, 1, 2, 10, 11, 14, 15, 16, 17, 18, 19, 21,
            )]
        with (output / "probe-results.jsonl").open("x") as file:
            for case in cases:
                result = await case
                file.write(json.dumps(result) + "\n")
                file.flush()
                print(f"{result['check']} · {result['actual']} "
                      f"· {'matched' if result['actual'] == result['expected'] else 'different'}",
                      flush=True)
    finally:
        await model.client.close()
        print(f"Probe spend ${model.cost:.6f} · wall {monotonic() - started:.2f}s", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
