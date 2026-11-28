from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from nightsuper.adapters.bank import BankAdapter
from nightsuper.adapters.calendar import CalendarAdapter
from nightsuper.adapters.mail import Mailpit
from nightsuper.storage import create_store


def test_external_smtp_guard(monkeypatch):
    monkeypatch.delenv("ALLOW_EXTERNAL_MAIL", raising=False)
    with pytest.raises(ValueError, match="pinned"):
        Mailpit("other.test")


@pytest.mark.integration
def test_smtp_and_rest_inbox():
    tag = uuid4().hex
    address = f"{tag}@maple-street.test"
    mail = Mailpit()
    message = EmailMessage()
    message["From"] = "tenant-2a@maple-street.test"
    message["To"] = address
    message["Subject"] = tag
    message["Message-ID"] = f"<{address}>"
    assert not mail.has_message(f"<{uuid4().hex}@maple-street.test>", sender=message["From"], recipients=[address])
    message.set_content("Sandbox integration message")
    mail.send(message, address)
    assert any(tag.encode() in raw for _, raw in mail.inbox(address))
    assert mail.has_message(message["Message-ID"], sender=message["From"], recipients=[address])


@pytest.mark.integration
def test_calendar_create_change_and_delete_owned_only(tmp_path):
    tag = uuid4().hex
    with create_store(tmp_path / "calendar.db") as db:
        db.execute("INSERT INTO work_orders(id, unit, category, urgency, state, opened_at) "
                   "VALUES ('wo', '2A', 'plumbing', 'emergency', 'TRIAGED', 'now')")
        adapter = CalendarAdapter(db, f"test-{tag}")
        try:
            adapter.prepare()
            begin = datetime.now(UTC).replace(microsecond=0)
            end = begin + timedelta(hours=1)
            assert adapter.is_free(begin, end)
            with pytest.raises(PermissionError):
                adapter.change("somebody-elses-event", begin, end, "Cannot change")
            with pytest.raises(PermissionError):
                adapter.delete("somebody-elses-event")
            assert not adapter.matches_event(tag, begin, end)
            adapter.create(tag, "wo", begin, end, "Visit")
            assert not adapter.is_free(begin, end)
            assert adapter.matches_event(tag, begin, end)
            adapter.change(tag, end, end + timedelta(hours=1), "Later visit")
            assert adapter.is_free(begin, end)
            assert not adapter.matches_event(tag, begin, end)
            assert adapter.matches_event(tag, end, end + timedelta(hours=1))
            adapter.delete(tag)
            assert adapter.is_free(end, end + timedelta(hours=1))
        finally:
            adapter.close()


@pytest.mark.integration
def test_bank_idempotency_destination_and_approval_boundary():
    adapter = BankAdapter()
    invoice_id = uuid4().hex
    key = uuid4().hex
    assert adapter.find_payment(key) is None
    payment = adapter.create_pending("northside", invoice_id, 38000, idempotency_key=key)
    assert adapter.find_payment(key) == payment
    assert payment["status"] == "pending"
    assert adapter.payment_statuses([payment["id"], "missing"]) == {payment["id"]: "pending"}
    assert payment["bank_last4"] == "2402"
    assert adapter.create_pending("northside", invoice_id, 38000) == payment
    headers = {"Authorization": f"Bearer {Path('/run/bank-agent/token').read_text()}"}
    base = "http://bank:8000/payments"
    assert httpx.get(f"{base}/status", params={"id": payment["id"]}).status_code == 403
    response = httpx.post(f"{base}/{payment['id']}/approve", headers=headers)
    assert response.status_code == 403
    response = httpx.post(base, headers=headers, json={
        "vendor_id": "northside", "invoice_id": invoice_id, "amount_cents": 38000,
        "bank_account": "9999",
    })
    assert response.status_code == 422
    assert not Path("/var/lib/nightsuper-bank/owner.key").exists()


def test_mailpit_tolerates_a_message_removed_after_search(monkeypatch):
    original = httpx.Client

    def handler(request):
        if request.url.path == "/api/v1/search":
            return httpx.Response(200, json={"messages": [{"ID": "expired"}, {"ID": "available"}]})
        if "expired" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=b"From: maintenance@maple-street.test\r\n\r\nReady.")

    monkeypatch.setattr(httpx, "Client", lambda **params: original(
        **params, transport=httpx.MockTransport(handler)))
    messages = list(Mailpit().inbox("tenant-2a@maple-street.test"))
    assert [identifier for identifier, _ in messages] == ["available"]


@pytest.mark.parametrize("field,value", [
    ("From", "other@porch.test"),
    ("To", "other@porch.test"),
    ("Cc", "other@porch.test"),
])
def test_message_id_receipt_rejects_different_participants(monkeypatch, field, value):
    original = httpx.Client
    message = EmailMessage()
    message["From"] = "manager@porch.test"
    message["To"] = "contractor@porch.test"
    message["Message-ID"] = "<visit@porch.test>"
    if field in message:
        message.replace_header(field, value)
    else:
        message[field] = value

    def handler(request):
        if request.url.path == "/api/v1/search":
            return httpx.Response(200, json={"messages": [{"ID": "same-id"}]})
        return httpx.Response(200, content=message.as_bytes())

    monkeypatch.setattr(httpx, "Client", lambda **params: original(
        **params, transport=httpx.MockTransport(handler)))
    with pytest.raises(ValueError, match="participants"):
        Mailpit().has_message("<visit@porch.test>", sender="manager@porch.test",
                              recipients=["contractor@porch.test"])
