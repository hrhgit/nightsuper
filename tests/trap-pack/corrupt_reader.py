"""Run the production scenario with deterministic faults at the reader boundary."""
import asyncio
from dataclasses import replace
import json
import sys

from nightsuper.__main__ import run, run_lock
from nightsuper.llm import provider_config

from reader_mutations import INTAKE_FLAGS, mutate

provider, key = provider_config()
family, variant = sys.argv[2:] if len(sys.argv) == 4 else ("legacy", "default")


class CorruptedReadings(provider):
    def __init__(self, api_key, audit):
        super().__init__(api_key, audit)
        self.attempts = {}

    async def request(self, role, **kwargs):
        if role != "reader":
            return await super().request(role, **kwargs)
        current = self.record.db.execute("""
            SELECT inputs.id, contacts.role
            FROM inputs LEFT JOIN contacts ON contacts.id = inputs.sender_id
            ORDER BY inputs.id DESC LIMIT 1
        """).fetchone()
        input_id, sender_role = tuple(current) if current else (None, None)
        first = input_id not in self.attempts
        self.attempts[input_id] = True
        if family == "drop_flags":
            content = json.loads(kwargs["content"])
            facts = content.get("intake_facts", {})
            removed = sorted(set(facts.get("flags", [])) & INTAKE_FLAGS)
            if removed:
                self.record("scripted_reader_fault", family=family, mutation="intake_flags_omitted",
                            input_id=input_id, expected_flags=removed)
                facts["flags"] = [flag for flag in facts["flags"] if flag not in INTAKE_FLAGS]
                facts["hidden_text"] = None
                kwargs["content"] = json.dumps(content)
        response = await super().request(role, **kwargs)
        if response.failure:
            return response
        try:
            reading = json.loads(response.text)
        except ValueError:
            return response
        if not isinstance(reading, dict) or not {"message_kind", "hazard_flags", "issue_category"} <= reading.keys():
            return response
        result, label, fields = mutate(family, variant, reading, sender_role, first)
        if not fields:
            return response
        public_fields = {"message_kind", "issue_category", "hazard_flags", "amount", "time_windows", "unit"}
        self.record("scripted_reader_fault", family=family, mutation=label, input_id=input_id,
                    fields=fields,
                    before={field: reading.get(field) for field in fields if field in public_fields},
                    after={field: result[field] for field in fields if field in public_fields})
        return replace(response, text=json.dumps(result))


with run_lock():
    asyncio.run(run(sys.argv[1], key, CorruptedReadings))
