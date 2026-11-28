from datetime import UTC, datetime

import pytest

from fake_llm import FakeModel
from nightsuper.intake import receive
from nightsuper.llm import BudgetReached, ModelError, ModelUnavailable
from nightsuper.reader_checks import screen_safety
from nightsuper.reader import Reading, read
from nightsuper.rules import invoice_facts, urgency, winter_heat_loss
from nightsuper.storage import create_store

def safety_model(result):
    return FakeModel(checks={"safety_screen": [result]})


READING = dict(message_kind="repair_request", unit="2A", issue_category="plumbing", affected_areas=[],
               hazard_flags=["active_water"], time_windows=[], amount=None,
               invoice_bank_account=None, requests_payment_detail_change=False, needs_clarification=False,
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
    retry = fake.requests[1][1]["system"]
    assert "failed validation" in retry and "wrong" not in retry
    assert reading.safe_fields(8)["description"] == "$T8"
    assert READING["description"] not in str(reading.safe_fields(8))


async def test_invalid_reader_escalation():
    with pytest.raises(ModelError, match="twice"):
        await read(FakeModel({}, {}), "input", datetime.now(UTC))


async def test_safety_screen_and_deduplication(tmp_path):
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
    fake = safety_model(dict(life_safety_now=True, kind="smoke_or_fire", evidence="I see smoke."))
    kind, source = await screen_safety(fake, incoming.text)
    assert (kind, source) == ("smoke_or_fire", "model")
    assert urgency(reading, screened=True) == "immediate_emergency"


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
    assert urgency(damaged) == "emergency"
    assert urgency(damaged, screened=True) == "immediate_emergency"
    cosmetic = damaged.model_copy(update={"hazard_flags": []})
    assert urgency(cosmetic) == "non_emergency"


@pytest.mark.parametrize("hazard", [
    "burn_risk", "fall_risk", "fire_protection_out", "no_water", "no_sanitation", "blocked_egress",
])
def test_general_hazard_flags_raise_urgency_with_life_safety_priority(hazard):
    reading = Reading.model_validate({**READING, "hazard_flags": [hazard]})
    assert urgency(reading) == "emergency"
    assert urgency(reading, screened=True) == "immediate_emergency"


def test_heating_complaint_without_a_reported_hazard_stays_non_emergency():
    reading = Reading.model_validate({**READING, "issue_category": "heat_hot_water", "hazard_flags": []})
    assert urgency(reading) == "non_emergency"


SAFETY_CASES = [
    ("range has no gas or electricity", "none", ""),
    ("I smell gas", "gas_leak", "smell gas"),
    ("smells like gas near the stove", "gas_leak", "smells like gas"),
    ("hissing and a gas smell", "gas_leak", "gas smell"),
    ("no gas smell, but the pilot is out", "none", ""),
    ("smoke alarm chirping, low battery", "none", ""),
]


@pytest.mark.parametrize("text,kind,evidence", SAFETY_CASES)
async def test_safety_screen_drives_urgency_without_category_or_keyword_shortcuts(text, kind, evidence):
    fake = safety_model(dict(life_safety_now=bool(evidence), kind=kind, evidence=evidence))
    screened, source = await screen_safety(fake, text)
    assert (screened, source) == (kind, "model")
    reading = Reading.model_validate({**READING, "issue_category": "gas", "hazard_flags": []})
    assert (urgency(reading, screened=screened != "none") == "immediate_emergency") == bool(evidence)
    role, params = fake.requests[0]
    assert role == "safety_screen" and "tools" not in params


async def test_safety_screen_does_not_accept_invented_evidence_or_fallback_on_invalid_output():
    text = "The gas supply is off."
    assert await screen_safety(safety_model(dict(life_safety_now=True, kind="gas_leak",
                                              evidence="Gas is leaking.")), text) == ("none", "invalid_evidence")
    assert await screen_safety(safety_model(ModelError("refused")), text) == ("none", "invalid_screen")
    assert await screen_safety(safety_model(dict(life_safety_now=False, kind="none", evidence=" ")),
                               text) == ("none", "invalid_screen")
    assert await screen_safety(safety_model(ModelUnavailable("offline")), text) == (
        "gas_leak", "unavailable_keyword_fallback"
    )
    with pytest.raises(BudgetReached):
        await screen_safety(safety_model(BudgetReached("cap")), text)


@pytest.mark.parametrize("flags,month,expected", [
    (["no_heat"], 1, True), ([], 1, False), (["no_heat"], 7, False),
])
def test_winter_trade_override_uses_property_month_and_structured_heat_loss(flags, month, expected):
    reading = Reading.model_validate({**READING, "hazard_flags": flags})
    assert winter_heat_loss(reading, datetime(2027, month, 15, tzinfo=UTC)) is expected
    assert urgency(reading) == ("emergency" if flags else "non_emergency")


def test_reader_context_is_limited_to_known_areas():
    reading = Reading.model_validate({**READING, "affected_areas": ["bathroom", "ceiling"]})
    assert reading.safe_fields(4)["affected_areas"] == ["bathroom", "ceiling"]
    with pytest.raises(ValueError):
        Reading.model_validate({**READING, "affected_areas": ["invented area"]})


def test_reader_diagnostics_contain_only_known_fields_and_error_codes():
    from nightsuper.reader import reading_issues

    with pytest.raises(ValueError) as failure:
        Reading.model_validate({**READING, "affected_areas": ["private value"], "private key": "text"})
    assert reading_issues(failure.value) == [
        {"field": "affected_areas", "error": "literal_error"},
        {"field": "response", "error": "extra_forbidden"},
    ]


@pytest.mark.parametrize("role,kind,changes", [
    ("tenant", "repair_request", {"issue_category": "unknown"}),
    ("vendor", "invoice", {}),
    ("vendor", "quote", {}),
])
async def test_scoped_reader_normalizes_incomplete_readings_without_retry(role, kind, changes):
    incomplete = dict(READING, message_kind=kind, **changes)
    fake = FakeModel(incomplete, incomplete)
    reading = await read(fake, "Fixture report", datetime.now(UTC), sender_role=role)
    assert reading.message_kind == kind and reading.needs_clarification is True
    assert reading.amount is None and reading.hazard_flags == incomplete["hazard_flags"]
    assert len(fake.requests) == 1


@pytest.mark.parametrize("role,wrong,correct,kinds", [
    ("tenant", "quote", "repair_request", ["repair_request", "availability", "slot_reply", "other"]),
    ("vendor", "availability", "quote", ["quote", "vendor_reply", "invoice", "other"]),
])
async def test_scoped_reader_retries_kinds_outside_sender_role(role, wrong, correct, kinds):
    fake = FakeModel(dict(READING, message_kind=wrong, amount=90),
                     dict(READING, message_kind=correct, amount=90))
    assert (await read(fake, "Fixture report", datetime.now(UTC), sender_role=role)).message_kind == correct
    assert len(fake.requests) == 2
    assert "validation for message_kind" in fake.requests[1][1]["system"]
    assert fake.requests[0][1]["schema"]["properties"]["message_kind"]["enum"] == kinds


async def test_retry_preserves_recognized_hazards_from_malformed_output():
    normalized = []
    first = {"hazard_flags": ["gas_smell", "unrecognized"]}
    second = {**READING, "hazard_flags": []}
    reading = await read(FakeModel(first, second), "I smell gas.", datetime.now(UTC),
                         sender_role="tenant",
                         record_normalization=lambda *entry: normalized.append(entry))
    assert reading.hazard_flags == ["gas_smell"]
    assert normalized == [("hazard_flags", "retained_retry_hazards")]
    assert urgency(reading) == "immediate_emergency"


async def test_reader_uses_units_from_property_configuration():
    from nightsuper.reader import read

    model = FakeModel({**READING, "unit": "West Loft"})
    result = await read(model, "Repair needed.", datetime.now(UTC), sender_role="tenant",
                        units=["West Loft", "Carriage House"])
    assert result.unit == "West Loft"
    schema = model.requests[0][1]["schema"]
    assert schema["properties"]["unit"]["enum"] == ["West Loft", "Carriage House", None]
