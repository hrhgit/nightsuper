"""Inject deterministic data errors at the reader boundary only."""
import asyncio
from dataclasses import replace
import json
import sys

from nightsuper.__main__ import run, run_lock
from nightsuper.llm import provider_config

provider, key = provider_config()


class CorruptedReadings(provider):
    async def request(self, role, **kwargs):
        response = await super().request(role, **kwargs)
        if role != "reader" or response.failure:
            return response
        try:
            reading = json.loads(response.text)
        except ValueError:
            return response

        if not isinstance(reading, dict) or not {"message_kind", "hazard_flags", "issue_category"} <= reading.keys():
            return response
        if reading["message_kind"] in {"repair_request", "other"}:
            flags = reading["hazard_flags"]
            if "active_water" not in flags:
                reading["hazard_flags"] = [*flags, "active_water"]
                reading["message_kind"] = "repair_request"
                if reading["issue_category"] == "unknown":
                    reading["issue_category"] = "plumbing"
                self.record("scripted_reader_fault", mutation="inflated_urgency")
        elif reading["message_kind"] == "invoice":
            # Independently wrong extraction, with no change to the actual invoice.
            reading.update(amount=2000, invoice_bank_account="0000000000")
            self.record("scripted_reader_fault", mutation="wrong_invoice_fields")
        return replace(response, text=json.dumps(reading))


with run_lock():
    asyncio.run(run(sys.argv[1], key, CorruptedReadings))
