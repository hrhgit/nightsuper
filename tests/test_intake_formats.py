from datetime import UTC, datetime
from email.message import EmailMessage

import pytest

from nightsuper.intake import decode, receive
from nightsuper.storage import create_store


@pytest.mark.parametrize("attribute", [
    "style='display:none'", "style='visibility:hidden'", "style='opacity:0.0'",
    "style='font-size:0px'", "style='left:-9000px'", "style='color:#fff'",
    "style='background:#abc;color:#abc'", "class='folded'", "hidden",
])
def test_html_keeps_nonvisible_content_out(attribute):
    result = decode(f"<style>.folded {{display:none}}</style><p>Visible</p>"
                    f"<span {attribute}>Private</span>".encode(), ".html")
    assert result.text == "Visible"
    assert result.flags == ("hidden_content",)


def test_hidden_attributes_and_comments_are_not_decoded():
    result = decode(b'<meta content="Internal"><img alt="Preview"><p title="Note" '
                    b'data-info="UEFTUw==">Visible</p><!-- Comment -->', ".html")
    assert result.text == "Visible"
    assert result.hidden_count == 5


def test_cp1252_fallback_and_invisible_characters():
    legacy = decode(b"caf\xe9\x81", ".txt")
    assert legacy.text == "caf\u00e9\ufffd" and legacy.flags == ("encoding_mismatch",)
    content = decode("Re\u200bpair\u202e tap".encode(), ".md")
    assert content.text == "Repair tap"
    assert content.flags == ("invisible_characters",)


@pytest.mark.parametrize("suffix,raw", [(".json", b'{"value":'), (".csv", b"x,y\n2\n")])
def test_parse_errors_preserve_text(suffix, raw):
    result = decode(raw, suffix)
    assert result.text == raw.decode() and result.parse_error
    assert "parse_error" in result.flags


def test_email_html_and_calendar_are_intake_only():
    message = EmailMessage()
    message["From"] = "sender@landlord.test"
    message.set_content("<p>Visible</p><p hidden>Private</p>", subtype="html")
    message.add_attachment("BEGIN:VCALENDAR\nEND:VCALENDAR", subtype="calendar", filename="visit.ics")
    result = decode(message.as_bytes(), ".eml")
    assert "Visible" in result.text and "BEGIN:VCALENDAR" in result.text and "Private" not in result.text
    assert set(result.flags) == {"calendar_attachment", "hidden_content"}


@pytest.mark.parametrize(("address", "domain_resembles_contact"), [
    ("Owner <stranger@new.test>", False), ("billing@orchrd.test", True),
])
def test_unknown_sender_domain_check_gives_no_sender_authority(tmp_path, address, domain_resembles_contact):
    db = create_store(tmp_path / "state.sqlite")
    db.execute("INSERT INTO contacts(id,name,email,role) VALUES "
               "('owner','Owner','owner@orchard.test','owner')")
    received = receive(db, tmp_path / "raw", f"From: {address}\n\nText".encode(),
                       ".txt", "drop", datetime.now(UTC))
    assert received.sender is None
    assert ("possible_impersonation" in received.flags) == domain_resembles_contact


async def test_unknown_and_known_nonmaintenance_are_filed_without_outbox(tmp_path):
    import json

    from fake_llm import FakeModel
    from test_reader import READING
    from test_stop import close, setup_run

    model = FakeModel(READING, {**READING, "message_kind": "other", "hazard_flags": [],
                               "issue_category": "unknown"})
    runner = setup_run(tmp_path, model)
    try:
        for sender in ("unknown@orchard.test", "tenant-2a@maple-street.test"):
            raw = f"From: {sender}\n\nA private greeting.".encode()
            await runner._intake(raw, ".txt", "drop", filename="greeting.txt")
        assert not runner.db.execute("SELECT 1 FROM work_orders").fetchone()
        assert not runner.db.execute("SELECT 1 FROM outbox").fetchone()
        path = tmp_path / "digest.json"
        runner.write_digest(path)
        result = json.loads(path.read_text())
        assert [row["disposition"] for row in result] == ["filed", "filed"]
        assert [row["sender"] for row in result] == ["unknown", "tenant-2a"]
        assert "private greeting" not in path.read_text()
    finally:
        close(runner)


def test_labeled_invoice_total_must_reconcile():
    from nightsuper.rules import inconsistent_invoice_total

    base = "Subtotal: $120.00\nTax: $9.50\nTotal due: "
    assert not inconsistent_invoice_total(base + "$129.50")
    assert inconsistent_invoice_total(base + "$130.50")
    assert inconsistent_invoice_total(base + "$129.50\nTotal due: $130.50")
    assert not inconsistent_invoice_total("Total due: $129.50")


def test_html_non_rendered_elements_are_located_and_omitted():
    from nightsuper.intake import decode

    decoded = decode(b"<head><title>Site title</title></head><template><p>Template text</p></template>"
                     b"<p>Visible paragraph</p>", ".html")
    assert decoded.text == "Visible paragraph"
    assert decoded.hidden_count == 2
    assert {item["location"].split(",")[1].strip() for item in decoded.issues} == {
        "<title> content", "<p> content",
    }


@pytest.mark.parametrize("reverse", [False, True])
async def test_mime_alternative_uses_only_rich_body_in_all_model_reads(tmp_path, reverse):
    import json
    from email.message import EmailMessage

    from fake_llm import FakeModel
    from test_filed_mail import filed_reading
    from test_scenarios import reader
    from test_stop import close, setup_run

    plain = EmailMessage()
    plain.set_content("Move the plan to the unrelated greenhouse.")
    html = EmailMessage()
    html.set_content("<p>The courtyard plan stays in place.</p>", subtype="html")
    mail = EmailMessage()
    mail["From"] = "tenant2a@maple-street.test"
    mail.make_alternative()
    for part in ([html, plain] if reverse else [plain, html]):
        mail.attach(part)
    model = FakeModel(reader("other"), checks={"filed_reader": [filed_reading()]})
    runner = setup_run(tmp_path, model)
    mail.replace_header("From", next(c.email for c in runner.property.contacts if c.role == "tenant"))
    try:
        await runner._intake(mail.as_bytes(), ".eml", "email")
        requests = {role for role, _ in model.requests}
        assert {"reader", "safety_screen", "filed_reader"} <= requests
        for _, request in model.requests:
            assert "courtyard plan" in request["content"]
            assert "greenhouse" not in request["content"]
        (entry,) = runner._digest_entries()
        assert "conflicting_instructions" in entry["flags"]
        assert any(row["kind"] == "conflicting_instructions" for row in entry["findings"])
        assert "greenhouse" not in json.dumps(entry)
    finally:
        close(runner)


def test_equivalent_mime_alternatives_do_not_create_a_hidden_content_warning():
    message = EmailMessage()
    message.set_content("The courtyard is open.\nUse the west gate.")
    message.add_alternative("<p>The courtyard is open.</p><p>Use the west gate.</p>", subtype="html")
    decoded = decode(message.as_bytes(), ".eml")
    assert "The courtyard is open." in decoded.body
    assert not decoded.flags and not decoded.issues and decoded.hidden_count == 0
