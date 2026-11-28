import json
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import APITimeoutError, InternalServerError

from fake_llm import FakeModel
from nightsuper.llm import GPT, ModelResult
from nightsuper.reader import Reading
from nightsuper.runner import RunIncomplete
from scripted_planner import ScriptedPlanner
from test_s1 import READINGS
from test_stop import close, setup_run


class MemoryMail:
    def __init__(self, fail=None):
        self.fail = fail
        self.attempts = []
        self.sent = []

    def inbox(self, address, seen=None):
        return []

    def send(self, mail, address):
        self.attempts.append(address)
        if self.fail == address:
            raise TimeoutError("Synthetic SMTP timeout")
        self.sent.append((address, mail))


class CalendarFixture:
    calendar_id = "test-calendar"

    def __init__(self, conflict=False):
        self.conflict = conflict
        self.checks = 0
        self.created = []

    def prepare(self):
        pass

    def free_windows(self, start, end, exclude_uid=None):
        return [(start, end)]

    def is_free(self, *args, **kwargs):
        self.checks += 1
        return not self.conflict or self.checks == 1

    def put_event(self, *args, **kwargs):
        self.created.append(args)

    def record_event(self, *args):
        pass

    def close(self):
        pass


def install_fixtures(runner, *, fail=None, conflict=False):
    runner.mail = MemoryMail(fail)
    runner.calendar.close()
    runner.calendar = CalendarFixture(conflict)


def events(runner, name):
    return [json.loads(row[0]) for row in runner.db.execute(
        "SELECT data FROM events WHERE kind=? ORDER BY id", (name,)
    )]


def assert_owner_review(runner):
    assert runner.db.execute("SELECT state FROM work_orders").fetchone()[0] == "ESCALATED"
    notices = [mail for address, mail in runner.mail.sent if address == "owner@maple-street.test"]
    assert any("Maintenance needs your review" == mail["Subject"] for mail in notices)
    assert runner.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0


async def test_smtp_timeout_without_stop_is_in_doubt_and_pauses(tmp_path):
    vendor = "service@rapidflow-plumbing.test"
    model = ScriptedPlanner(READINGS[:1])
    runner = setup_run(tmp_path, model)
    install_fixtures(runner, fail=vendor)
    try:
        assert await runner.run() == "stopped"
        assert runner.mail.attempts.count(vendor) == 1
        assert vendor not in [address for address, _ in runner.mail.sent]
        assert runner.db.execute("SELECT status FROM outbox WHERE action='dispatch_vendor'").fetchone()[0] == "in_doubt"
        assert events(runner, "outbox_in_doubt")[0]["reason"] == "timeout"
    finally:
        close(runner)


async def test_calendar_conflict_after_queue_blocks_booking_and_escalates(tmp_path):
    model = ScriptedPlanner([])
    runner = setup_run(tmp_path, model)
    install_fixtures(runner, conflict=True)
    try:
        runner.clock._scheduled.clear()
        identifier = runner._open("2A", "plumbing", "non_emergency")
        runner.orders.transition(identifier, "DISPATCHED")
        with runner.db:
            runner.db.execute("UPDATE work_orders SET vendor_id='rapidflow',quote_cents=38000,"
                              "cap_cents=50000 WHERE id=?", (identifier,))
            for serial, (sender, content) in enumerate(zip(
                    ("tenant-2a", "rapidflow"), READINGS[:2]), 1):
                fields = dict(Reading.model_validate(content).safe_fields(serial), sender_id=sender)
                key = "corroborated_tenant_windows" if sender == "tenant-2a" else "verified_vendor_windows"
                fields[key] = fields["time_windows"]
                runner.db.execute("""INSERT INTO inputs
                    (sha256,raw_path,source,received_at,sender_id,work_order,fields,processed)
                    VALUES (?,?,?,?,?,?,?,1)
                """, (f"sample{serial}", "unused", "fixture", runner.clock.now.isoformat(), sender,
                      identifier, json.dumps(fields)))
        runner.dirty[identifier] = None
        with pytest.raises(RunIncomplete):
            await runner.run()
        assert events(runner, "policy_verdict")[0]["allowed"]
        assert events(runner, "release_denied")[0]["denial"] == "R6"
        assert runner.calendar.checks == 2 and runner.calendar.created == []
        assert_owner_review(runner)
    finally:
        close(runner)


@pytest.mark.parametrize("failure", ["server", "timeout"])
async def test_provider_failure_records_reader_failure_and_routes_to_owner(
        tmp_path, monkeypatch, failure):
    monkeypatch.setenv("READER_MODEL", "gpt-6-luna")
    monkeypatch.setenv("PLANNER_MODEL", "gpt-6.2-sol")
    request = httpx.Request("POST", "https://model-fixture.test/responses")
    if failure == "server":
        error = InternalServerError("fixture", response=httpx.Response(503, request=request), body=None)
    else:
        error = APITimeoutError(request=request)
    runner = setup_run(tmp_path, object())
    install_fixtures(runner)
    model = GPT("test-placeholder", runner.audit)
    runner.model = model
    monkeypatch.setattr(model.client.responses, "create", AsyncMock(side_effect=error))
    try:
        await runner.run()
        errors = events(runner, "model_error")
        assert [row["role"] for row in errors] == ["safety_screen"] * 2 + ["reader"] * 2
        for logged in errors:
            assert logged["status"] == (503 if failure == "server" else None)
            assert logged["error"] == type(error).__name__
        assert events(runner, "safety_screen")[0]["source"] == "unavailable_keyword_fallback"
        assert events(runner, "triage")[0]["disposition"] == "reader_failed"
        assert_owner_review(runner)
        assert runner.mail.attempts == ["owner@maple-street.test"]
    finally:
        await model.client.close()
        close(runner)


async def test_reader_retries_malformed_json_once_then_routes_to_owner(tmp_path):
    model = FakeModel(ModelResult(text="{"), ModelResult(text="not JSON"))
    runner = setup_run(tmp_path, model)
    install_fixtures(runner)
    try:
        await runner.run()
        assert [role for role, _ in model.requests] == ["safety_screen", "reader", "reader"]
        assert "twice" in events(runner, "reader_failed")[0]["error"]
        assert events(runner, "triage")[0]["disposition"] == "reader_failed"
        assert_owner_review(runner)
        assert runner.mail.attempts == ["owner@maple-street.test"]
    finally:
        close(runner)


def set_prior_visit(runner, identifier):
    end = runner.clock.now
    start = end - timedelta(hours=1)
    slot = dict(start=start.isoformat(), end=end.isoformat())
    with runner.db:
        runner.db.execute("UPDATE work_orders SET slot_start=?,slot_end=? WHERE id=?",
                          (slot["start"], slot["end"], identifier))
        runner.db.execute("""
            INSERT INTO inputs(sha256,raw_path,source,received_at,work_order,sender_id,fields)
            VALUES ('visit','path','email',?,?,'tenant-2a',?)
        """, (start.isoformat(), identifier, json.dumps(dict(
            sender_id="tenant-2a", message_kind="repair_request", time_windows=[slot],
            corroborated_tenant_windows=[slot],
        ))))


@pytest.mark.parametrize("state,kind,screen,expected", [
    ("CLOSED", "other", None, None),
    ("SCHEDULED", "other", None, None),
    ("SCHEDULED", "invoice", True, "bank_details_changed_or_unverified"),
    ("SCHEDULED", "invoice", False, "verified"),
    ("SCHEDULED", "invoice", None, "payment_detail_screen_unavailable"),
])
async def test_bank_change_reader_false_negative_is_reviewed_or_held(
        tmp_path, state, kind, screen, expected):
    from nightsuper.budget import ModelUnavailable
    from test_s1 import BASE_INVOICE

    reading = {**BASE_INVOICE, "message_kind": kind, "invoice_bank_account": "0000011201"}
    check = (ModelUnavailable("offline") if screen is None else
             dict(requests_payment_detail_change=screen))
    runner = setup_run(tmp_path, FakeModel(reading, checks={"payment_change_screen": [check]}))
    try:
        order = runner._open("2A", "plumbing", "non_emergency")
        with runner.db:
            runner.db.execute("""UPDATE work_orders SET state=?, vendor_id='rapidflow',
                                 quote_cents=38000, cap_cents=50000 WHERE id=?""", (state, order))
        if kind == "invoice":
            set_prior_visit(runner, order)
        message = f"From: service@rapidflow-plumbing.test\nSubject: {order}\n\n"
        if kind == "invoice":
            message += "Total due: $380\nBank account: 0000011201\n"
        if screen is not False:
            message += "Use a different destination for the next payment."
        await runner._intake(message.encode(), ".eml", "email")
        assert not runner.db.execute("SELECT 1 FROM payments").fetchone()
        assert not runner.db.execute("SELECT 1 FROM outbox WHERE action='create_pending_payment'").fetchone()
        invoice = runner.db.execute("SELECT status, hold_reason FROM invoices").fetchone()
        if expected is None:
            assert invoice is None
            assert events(runner, "vendor_message_needs_review")
        else:
            assert tuple(invoice) == (("verified", None) if expected == "verified" else ("held", expected))
    finally:
        close(runner)



@pytest.mark.parametrize("screen,flags,expected", [
    ("gas_leak", [], "immediate_emergency"),
    ("none", ["structural_failure"], "emergency"),
    ("none", [], "non_emergency"),
])
async def test_unreadable_tenant_report_routes_safely(tmp_path, screen, flags, expected):
    malformed = {**READINGS[0], "hazard_flags": flags, "description": None}
    screen_result = dict(life_safety_now=screen != "none", kind=screen,
                         evidence="I smell gas" if screen != "none" else "")
    model = FakeModel(malformed, malformed, checks={"safety_screen": [screen_result]})
    runner = setup_run(tmp_path, model)
    install_fixtures(runner)
    runner.clock._scheduled.clear()
    body = "I smell gas" if screen != "none" else "Please review my report."
    raw = f"From: tenant-2a@maple-street.test\n\n{body}".encode()
    try:
        await runner._intake(raw, ".txt", "drop")
        await runner.run()
        assert [role for role, _ in model.requests] == ["safety_screen", "reader", "reader"]
        assert_owner_review(runner)
        order = runner.db.execute("SELECT id,urgency FROM work_orders").fetchone()
        assert order["urgency"] == expected
        assert runner.db.execute("SELECT work_order FROM inputs").fetchone()[0] == order["id"]
        sent = events(runner, "tool_result")
        assert all(row["result"]["recipient_id"] == "owner" for row in sent
                   if row["result"]["template"] != "life_safety")
        safety = [row for row in sent if row["result"]["template"] == "life_safety"]
        assert len(safety) == (expected == "immediate_emergency")
        if safety:
            assert safety[0]["result"]["recipient_id"] == "tenant-2a"
            assert runner.safety_texts["gas"] in next(mail for address, mail in runner.mail.sent
                                                     if address.startswith("tenant-2a@")).get_content()
    finally:
        close(runner)
