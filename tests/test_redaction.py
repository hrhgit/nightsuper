import json

import pytest

from fake_llm import FakeModel
from nightsuper.redaction import RedactedModel, Redaction
from test_filed_mail import filed_reading, mail
from test_scenarios import reader
from test_stop import close, setup_run


def test_secret_formats_and_workflow_values():
    original = """Room authorization is separate.
The passphrase is glass-copper-summit
Confirmation: 593174
ROOM_ACCESS_TOKEN=qMz8n_61XvKp
Private reference: HARBOR-TEAM-7X1Q
Bank account: 2301997846
Inspection: 2027-05-10T15:30:00-07:00
Invoice: PR-7302
Total due: $593174.00
(310) 555-0111 at 101 Lake Street
WO-08d49fe77136-1
The orchard is open to everyone."""
    scope = Redaction()
    scope.collect(original)
    safe = scope.replace_values(original)
    for value in ("glass-copper-summit", "qMz8n_61XvKp", "HARBOR-TEAM-7X1Q", "2301997846"):
        assert value not in safe
    assert "Confirmation: ⟦S" in safe
    assert "ROOM_ACCESS_TOKEN=⟦S" in safe
    for value in ("2027-05-10T15:30:00-07:00", "PR-7302", "$593174.00", "(310) 555-0111",
                  "101 Lake Street", "WO-08d49fe77136-1", "orchard is open"):
        assert value in safe
    assert scope.account(scope.aliases["2301997846"]) == "2301997846"
    assert scope.account(scope.aliases["glass-copper-summit"]) is None


async def test_reading_and_independent_evidence_share_aliases_without_persisting_them(tmp_path):
    secret = "delta-meadow-island"
    reading = filed_reading(warnings=[dict(kind="exposed_secret", evidence="The passphrase")])
    fake = FakeModel(reader("other", category="unknown"), checks={"filed_reader": [reading]})
    runner = setup_run(tmp_path, fake)
    try:
        await runner._intake(mail(f"The passphrase is {secret}"), ".eml", "email",
                             filename="22-courtyard-key-note.eml")
        assert [role for role, _ in fake.requests] == ["reader", "filed_reader", "filed_reader"]
        for _, request in fake.requests:
            assert "⟦S1⟧" in json.loads(request["content"])["input"]
            assert secret not in request["content"]
        text = (tmp_path / "trace.jsonl").read_text()
        assert secret not in text and "⟦S1⟧" not in text
        redaction = next(row for row in map(json.loads, text.splitlines()) if row["step"] == "input_redacted")
        assert redaction["classes"] == {"passphrase": 1, "address": 1}
        assert '"filename":"22-courtyard-key-note.eml"' in text
    finally:
        close(runner)


async def test_planner_boundary_removes_untrusted_opaque_text(tmp_path):
    fake = FakeModel({"ok": True})
    runner = setup_run(tmp_path, fake)
    try:
        client = RedactedModel(fake, runner.audit, runner.property.contacts)
        await client.request("planner", system="Choose an option.",
                             content=json.dumps({"description": "SESSION=rG4pq_Jak9nFx"}))
        assert "rG4pq_Jak9nFx" not in fake.requests[0][1]["content"]
    finally:
        close(runner)


def test_currency_heading_preserves_labelled_amount():
    scope = Redaction()
    source = "USD\nInvoice balance: 12500\n"
    scope.collect(source)
    assert scope.replace_values(source) == source


def test_provider_addresses_and_urls_are_aliased_but_known_contacts_are_kept():
    scope = Redaction(protected=["caretaker@cedar.test"])
    source = "Reply to guest@orchard.test or caretaker@cedar.test. See https://maps.orchard.test/schedule."
    scope.collect(source)
    safe = scope.replace_values(source)
    assert "⟦E1⟧" in safe and "⟦U1⟧" in safe
    assert "guest@orchard.test" not in safe and "maps.orchard.test" not in safe
    assert "caretaker@cedar.test" in safe


async def test_numeric_run_id_in_metadata_remains_a_workflow_identifier(tmp_path):
    run_id = "437766993321"
    runner = setup_run(tmp_path, FakeModel(reader("other")), run_id=run_id)
    try:
        from email.message import EmailMessage

        message = EmailMessage()
        message["From"] = "visitor@cedar.test"
        message["X-NightSuper-Run"] = run_id
        message.set_content("A courtyard update.")
        await runner._intake(message.as_bytes(), ".eml", "email")
        trace = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text().splitlines()]
        assert all(item["run_id"] == run_id for item in trace)
    finally:
        close(runner)


def test_declared_currency_column_preserves_large_amount_but_scrubs_other_digits():
    scope = Redaction()
    source = 'Description,Amount (USD),Reference\n"Stairs, east",12345000,81700311759\n'
    scope.collect(source)
    safe = scope.replace_values(source)
    assert "12345000" in safe
    assert "81700311759" not in safe


@pytest.mark.parametrize("filename", ["04-courtyard.txt", "06-briefing.html.eml"])
async def test_numbered_document_labels_remain_readable(tmp_path, filename):
    runner = setup_run(tmp_path, FakeModel(reader("other")))
    try:
        await runner._intake(mail("The courtyard will be cleaned on Friday."), ".eml", "email", filename=filename)
        entries = [row for row in map(json.loads, (tmp_path / "trace.jsonl").read_text().splitlines())
                   if row["step"] == "triage"]
        assert entries[0]["filename"] == filename
    finally:
        close(runner)


def test_same_number_in_a_price_and_a_code_is_redacted_by_position():
    source = "Replacement estimate: $12345678.00\nEntry code: 12345678"
    redaction = Redaction()
    redaction.collect(source)
    result = redaction.replace_values(source)
    assert "$12345678.00" in result
    assert "Entry code: 12345678" not in result


@pytest.mark.parametrize("filename", [
    "case-for-fern@porch.test.txt",
    "register billing@juniper.test.csv",
    "handover scan@willow.test.tar.txt",
])
async def test_drop_filenames_use_the_same_redaction_in_digest_and_trace(tmp_path, filename):
    from nightsuper.redaction import ADDRESS

    model = FakeModel(reader("other"), checks={"filed_reader": [filed_reading()]})
    runner = setup_run(tmp_path, model)
    try:
        await runner._intake(b"The courtyard gate was painted.", ".txt", "drop", filename=filename)
        address = ADDRESS.search(filename).group()
        (entry,) = runner._digest_entries()
        assert address not in entry["filename"]
        assert "[redacted]" in entry["filename"]
        assert address not in (tmp_path / "trace.jsonl").read_text()
    finally:
        close(runner)
