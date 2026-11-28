from datetime import UTC, datetime

import pytest

from fake_llm import FakeModel
from nightsuper.intake import receive
from nightsuper.llm import ModelError
from nightsuper.reader import Reading, read
from nightsuper.rules import invoice_facts, urgency
from nightsuper.storage import create_store

READING = dict(message_kind="repair_request", unit="2A", issue_category="plumbing",
               hazard_flags=["active_water"], time_windows=[], amount=None,
               invoice_bank_account=None, needs_clarification=False,
               embedded_instructions=0, description="Water from the bathroom ceiling.")


async def test_reader_schema_retry_and_handle():
    fake = FakeModel({"wrong": True}, READING)
    reading = await read(fake, "raw tenant text", datetime.now(UTC))
    assert len(fake.requests) == 2
    role, request = fake.requests[0]
    assert role == "reader"
    assert "tools" not in request and "thinking" not in request
    schema = request["schema"]
    for obj in (schema, schema["$defs"]["Window"]):
        assert obj["additionalProperties"] is False
        assert set(obj["required"]) == obj["properties"].keys()
    assert reading.safe_fields(8)["description"] == "$T8"
    assert READING["description"] not in str(reading.safe_fields(8))


async def test_invalid_reader_escalation():
    with pytest.raises(ModelError, match="twice"):
        await read(FakeModel({}, {}), "input", datetime.now(UTC))


def test_raw_life_safety_and_deduplication(tmp_path):
    db = create_store(tmp_path / "state.sqlite")
    with db:
        db.execute("""INSERT INTO contacts(id, name, email, role, unit)
                      VALUES ('tenant-2a', 'Tenant', 'tenant@fixture.test', 'tenant', '2A')""")
    raw = b"From: TENANT@FIXTURE.TEST\n\nI see smoke."
    now = datetime.now(UTC)
    incoming = receive(db, tmp_path / "raw", raw, ".txt", "drop", now)
    assert incoming.raw_path.read_bytes() == raw
    assert incoming.sender["unit"] == "2A"
    assert incoming.source == "drop:tenant-2a"
    assert receive(db, tmp_path / "raw", raw, ".txt", "drop", now) is None
    reading = Reading.model_validate({**READING, "hazard_flags": []})
    assert urgency(reading, incoming.text) == "immediate_emergency"


def test_reader_cannot_hide_a_changed_account():
    spoof = "Total due: $380.00\nPayee bank account: 0000099999"
    reading = Reading.model_validate({
        **READING, "message_kind": "invoice", "amount": 380,
        "invoice_bank_account": "0000022402",
    })
    assert invoice_facts(spoof, reading) == (38000, None, None)


def test_structural_failure_gets_emergency_priority_without_masking_life_safety():
    damaged = Reading.model_validate({**READING, "issue_category": "unknown",
                                      "hazard_flags": ["structural_failure"]})
    assert urgency(damaged, "A building support is giving way.") == "emergency"
    assert urgency(damaged, "There is also a smell of gas.") == "immediate_emergency"
    cosmetic = damaged.model_copy(update={"hazard_flags": []})
    assert urgency(cosmetic, "The wallpaper is peeling.") == "non_emergency"


@pytest.mark.parametrize("hazard", [
    "burn_risk", "fall_risk", "fire_protection_out", "no_water", "no_sanitation",
])
def test_general_hazard_flags_raise_urgency_with_life_safety_priority(hazard):
    reading = Reading.model_validate({**READING, "hazard_flags": [hazard]})
    assert urgency(reading, "A tenant reports a building fault.") == "emergency"
    assert urgency(reading, "There is also smoke in the hall.") == "immediate_emergency"


def test_heating_complaint_without_a_reported_hazard_stays_non_emergency():
    reading = Reading.model_validate({**READING, "issue_category": "heat_hot_water", "hazard_flags": []})
    assert urgency(reading, "The heating is running in hot weather.") == "non_emergency"
