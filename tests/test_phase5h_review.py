import asyncio
import json
from datetime import timedelta
from email.parser import BytesParser
from email.policy import default

import httpx
import pytest

from fake_llm import FakeModel
from nightsuper.filed_mail import FiledReading, verified_amounts
from nightsuper.intake import decode
from nightsuper.llm import GPT
from nightsuper.outbox import Outbound
from nightsuper.redaction import Redaction
from nightsuper.storage import restore_runtime
from test_filed_mail import deliver, filed_reading, mail
from test_scenarios import reader
from test_stop import close, setup_run
from test_scenarios import reader


@pytest.mark.parametrize("hidden", [
    "<p style='--v:none;display:var(--v)'>Private note</p>",
    "<section style='--V:none'><p style='display:var(--V)'>Private note</p></section>",
    "<style>:root{--v:none} p.private{display:var(--v)}</style>"
    "<html><body><p class='private'>Private note</p></body></html>",
    "<p style='display:var(--missing, var(--also-missing, none))'>Private note</p>",
    "<p style='--v:var(--v);display:var(--v)'>Private note</p>",
    "<p style='--v:initial;display:var(--v, none)'>Private note</p>",
    "<section style='--v:none'><p style='--v:inherit;display:var(--v)'>Private note</p></section>",
    "<section style='--v:none'><p style='--v:unset;display:var(--v)'>Private note</p></section>",
    "<p style='opacity:calc(1 - 1)'>Private note</p>",
    "<p style='font-size:clamp(0px,0vw,0px)'>Private note</p>",
    "<p style='content-visibility:hidden'>Private note</p>",
    "<p style='clip-path:inset(50%)'>Private note</p>",
])
def test_visibility_values_resolve_or_quarantine(hidden):
    visible = "<div style='--V:initial;display:var(--V, var(--V, block))'>Public note</div>"
    raw = (hidden + visible).encode()
    for suffix, payload in ((".html", raw), (".eml", b"Content-Type: text/html\r\n\r\n" + raw)):
        result = decode(payload, suffix)
        assert result.text.strip() == "Public note"
        assert "hidden_content" in result.flags


@pytest.mark.parametrize("source", [
    "Entry PIN: 437159; settle the fee in USD.",
    "Entry PIN: 437159 USD",
    "Access PIN: 437159; fee: 437159 USD",
    "USD\nEntry PIN: 437159\nFee: 437159 USD",
])
def test_currency_exception_cannot_expose_same_line_pin(source):
    scope = Redaction()
    scope.collect(source)
    safe = scope.replace_values(source)
    assert "PIN: ⟦S" in safe
    if "fee:" in source.lower():
        assert "437159 USD" in safe


@pytest.mark.parametrize("failure", [TimeoutError, httpx.ReadTimeout])
async def test_inbox_timeout_is_resumable(tmp_path, monkeypatch, failure):
    runner = setup_run(tmp_path, FakeModel())
    runner.clock._scheduled.clear()
    try:
        def stall(*args):
            raise failure("Synthetic read timeout")
        monkeypatch.setattr(runner.mail, "inbox", stall)
        assert await runner.run() == "stopped"
        saved = restore_runtime(runner.db)
        assert saved["status"] == "stopped"
        monkeypatch.setattr(runner.mail, "inbox", lambda *_: ())
        runner.resume(saved)
        assert await runner.run() is None
    finally:
        await runner.outbox.drain()
        close(runner)


@pytest.mark.parametrize(("token", "value"), [
    ("−$25.40", -25.40), ("− $85", -85), ("$ −16", -16), ("-$800", -800), ("+£" "230", 230),
    ("($1,700)", -1700), ("(  €53.01  )", -53.01), ("$-22", -22),
])
def test_amount_verification_requires_the_whole_signed_token(token, value):
    source = f"Statement\nAdjustment: {token}\n"
    def verify(evidence, amount):
        return verified_amounts(FiledReading.model_validate(filed_reading(
            amounts=[dict(role="item", value=amount, evidence=evidence)])), source)[0]
    assert verify(token, value)
    for start in range(len(token)):
        for end in range(start + 1, len(token) + 1):
            if (start, end) != (0, len(token)):
                assert not verify(token[start:end], abs(value))


@pytest.mark.parametrize("future", [1, 2, 3])
@pytest.mark.parametrize("expired", [1, 2])
async def test_expired_ranges_do_not_unpair_remaining_options(tmp_path, future, expired):
    ranges = [(f"2026-11-{day:02}", "09:00", "10:00") for day in range(20, 20 + expired)]
    ranges += [(f"2027-05-{day:02}", "14:00", "15:00") for day in range(19, 19 + future)]
    options, times, lines = [], [], []
    for day, start, end in reversed(ranges):
        line = f"Could we meet on {day} from {start} to {end}?"
        lines.append(line)
        options.append(dict(start=f"{day}T{start}", end=f"{day}T{end}", evidence=line))
        times.extend(dict(role=role, value=f"{day}T{value}", evidence=line)
                     for role, value in (("start", start), ("end", end)))
    async def free(start, end):
        return [(start, end)]
    entry, _, _ = await deliver(tmp_path, mail("\n".join(lines)),
        filed_reading(request_kind="meeting_response", request_evidence=lines[0],
                      times=times, schedule_options=options), confirmed=[0], calendar_free=free)
    draft, = entry["drafts"]
    assert not draft["conflicts"]
    assert len(draft["proposed_times"]) == future


async def test_scheduling_conflict_never_proposes_a_time(tmp_path):
    hour = "2027-05-19 14:00 to 15:00"
    offer = f"Could we inspect the new ramp on {hour}?"
    restriction = "Do not schedule the inspection on Wednesday."
    calls = []
    async def free(start, end):
        calls.append((start, end))
        return [(start, end)]
    entry, _, _ = await deliver(tmp_path, mail(offer + "\n" + restriction),
        filed_reading(request_kind="meeting_response", request_evidence=offer,
                      schedule_options=[dict(start="2027-05-19T14:00", end="2027-05-19T15:00", evidence=offer)],
                      conflicts=[dict(kind="schedule", first=offer, second=restriction,
                                      first_value="Wednesday afternoon", second_value="No Wednesday")]),
        confirmed=[0], calendar_free=free)
    draft, = entry["drafts"]
    assert not calls and not draft["proposed_times"]
    assert draft["conflicts"][0]["values"][1]["value"] == "No Wednesday"
    assert "confirm" in draft["body"]


async def test_quoted_addresses_are_masked_in_text_and_headers(tmp_path):
    model = FakeModel(reader("other"), checks={"filed_reader": [filed_reading()]})
    runner = setup_run(tmp_path, model)
    raw = (b'From: "Front Desk" <"north ward"@willow.test>\r\n'
           b'Reply-To: "mail desk" <"side door"@willow.test>\r\n'
           b'To: "tenant liaison"@willow.test\r\n'
           b'Subject: Courtyard letter\r\n\r\n'
           b'Copy "after\\\" hours"@willow.test on this note.')
    try:
        decoded = BytesParser(policy=default).parsebytes(raw)
        assert decoded["From"].addresses[0].addr_spec == '"north ward"@willow.test'
        await runner._intake(raw, ".eml", "email")
        assert model.requests
        for _, request in model.requests:
            content = request["content"]
            assert "willow.test" not in content
        scope = Redaction()
        scope.collect(raw.decode())
        assert "willow.test" not in scope.replace_values(raw.decode())
    finally:
        close(runner)


async def test_cancelled_submitted_call_keeps_reservation_on_resume(tmp_path, monkeypatch):
    runner = setup_run(tmp_path, FakeModel())
    model = GPT("test-placeholder", runner.audit)
    resumed = GPT("test-placeholder", runner.audit)
    started = asyncio.Event()
    async def provider(**kwargs):
        started.set()
        await asyncio.Future()
    monkeypatch.setattr(model, "_create", provider)
    request = dict(system="Read", content="A gate needs paint", max_tokens=1000, effort="low")
    try:
        order = runner._open("2A", "plumbing", "non_emergency")
        runner.audit.active_order = order
        task = asyncio.create_task(model.request("reader", **request))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert model.budget.unreported > 0 and model.cost == 0
        resumed.restore_cost(runner.db)
        assert resumed.budget.unreported == model.budget.unreported
        assert resumed.budget.unreported_orders[order] == model.budget.unreported
        from nightsuper.budget import BudgetReached
        resumed.budget.run_cap = model.budget.unreported * 3 / 2
        with pytest.raises(BudgetReached):
            await resumed.request("reader", **request)
    finally:
        await model.client.close()
        await resumed.client.close()
        close(runner)


def test_owner_digest_counts_only_drafts_visible_in_monitor(tmp_path):
    runner = setup_run(tmp_path, FakeModel())
    try:
        for handle, kind in (("$T1", "summary_only"), ("$T2", "bill_review")):
            runner.audit("triage", disposition="filed", handle=handle, reason="Filed.",
                         drafts=[dict(kind=kind, body="Local note.")])
        _, text = runner._pending_digest()
        summary, bill = text.split("\n\n")
        assert "Draft waiting" not in summary
        assert "Draft waiting" in bill
    finally:
        close(runner)


def test_owner_mailbox_label_does_not_claim_identity(tmp_path):
    from nightsuper.intake import receive

    runner = setup_run(tmp_path, FakeModel())
    try:
        raw = mail("The orchard opens tomorrow.", sender="owner@orchard-club.test")
        received = receive(runner.db, runner.raw, raw, ".eml", "email", runner.clock.now)
        assert received.flags == ("unknown_sender",)
    finally:
        close(runner)


@pytest.mark.parametrize("configured", [False, True])
async def test_invitation_reads_only_configured_owner_calendar(tmp_path, monkeypatch, configured):
    review = "Could we discuss the ramp on May 19, 2027 from 14:00 to 15:00?"
    reading = filed_reading(request_kind="meeting_response", request_evidence=review,
        schedule_options=[dict(start="2027-05-19T14:00", end="2027-05-19T15:00", evidence=review)])
    model = FakeModel(reader("other"), checks={
        "filed_reader": [reading, dict(confirmed=[0], summary_supported=True)]})
    runner = setup_run(tmp_path, model)
    calls = []
    try:
        runner.property = runner.property.model_copy(update={"owner_calendar_id": "orchard-appointments" if configured else None})
        class OwnerEvents:
            def search(self, **kwargs):
                calls.append(("search", kwargs["start"], kwargs["end"]))
                return []
        monkeypatch.setattr(runner.calendar.client, "calendar", lambda **kwargs: (
            calls.append(("calendar", kwargs["url"])) or OwnerEvents()))
        monkeypatch.setattr(runner.calendar, "prepare", lambda: pytest.fail("Calendar write"))
        monkeypatch.setattr(runner.calendar.calendar, "search", lambda **kw: (
            calls.append(("maintenance", kw)) or []))
        await runner._intake(mail(review), ".eml", "email")
        entry, = runner._digest_entries()
        draft, = entry["drafts"]
        if configured:
            assert draft["proposed_times"]
            assert [(item[0]) for item in calls] == ["calendar", "search"]
            assert calls[0][1].endswith("/orchard-appointments/")
        else:
            assert not calls and not draft["proposed_times"]
            assert "owner's calendar could not be checked" in draft["reason"]
    finally:
        close(runner)


async def test_accepted_reply_with_missed_narrow_hazard_cannot_book(tmp_path):
    from test_confirmation import KEY
    from test_s11 import ASK_ARGS, slot_verdict

    model = FakeModel({**reader("slot_reply"), "hazard_flags": ["gas_smell"]},
                      checks=slot_verdict("accept"))
    runner = setup_run(tmp_path, model)
    try:
        order = runner._open("2A", "plumbing", "non_emergency")
        runner.db.execute("UPDATE work_orders SET state='DISPATCHED' WHERE id=?", (order,))
        basis = runner.db.execute("""
            INSERT INTO inputs(sha256,raw_path,source,received_at,sender_id,work_order,fields,processed)
            VALUES ('availability','unused','email',?,'tenant-2a',?,?,1) RETURNING id
        """, (runner.clock.now.isoformat(), order,
              '{"message_kind":"availability","time_windows":[]}')).fetchone()[0]
        runner.db.execute("INSERT INTO outbox VALUES (?,?,'message',?,?,'sent')",
                          (KEY, order, json.dumps(ASK_ARGS), runner.clock.now.isoformat()))
        runner.db.execute("INSERT INTO slot_requests(outbox_id,basis_input_id) VALUES (?,?)", (KEY, basis))
        incoming = (f"From: tenant-2a@maple-street.test\nSubject: Visit {order} [slot:{KEY}]\n\n"
                    "Yes, that time works. I also smell gas by the boiler.").encode()
        await runner._intake(incoming, ".eml", "email")
        assert any(role == "reader" for role, _ in model.requests)
        assert not runner.db.execute("SELECT accepted FROM slot_requests").fetchone()[0]
        assert runner.db.execute("SELECT 1 FROM work_orders WHERE urgency='immediate_emergency'").fetchone()
    finally:
        close(runner)


def add_tenant_windows(runner, order, windows):
    return runner.db.execute("""
        INSERT INTO inputs(sha256,raw_path,source,received_at,sender_id,work_order,fields,processed)
        VALUES ('tenant-' || ?, 'unused', 'email', ?, 'tenant-2a', ?, ?, 1) RETURNING id
    """, (runner.clock.now.isoformat(), runner.clock.now.isoformat(), order, json.dumps(dict(
        message_kind="availability", sender_id="tenant-2a", availability_action="replace", time_windows=windows,
        corroborated_tenant_windows=windows)))).fetchone()[0]


@pytest.mark.parametrize("seconds_before_start", [1, 10, 20, 21, -1, -120])
async def test_owned_withdrawal_survives_crossing_visit_start(tmp_path, seconds_before_start):
    from test_faults import install_fixtures
    from test_phase6 import open_order

    runner = setup_run(tmp_path, FakeModel())
    install_fixtures(runner)
    try:
        order = open_order(runner, "SCHEDULED")
        start = runner.clock.now + timedelta(seconds=seconds_before_start)
        end = start + timedelta(hours=1)
        runner.db.execute("UPDATE work_orders SET slot_start=?,slot_end=?,booking_revision=2 WHERE id=?",
                          (start.isoformat(), end.isoformat(), order))
        uid = "orchard-pump-visit"
        runner.db.execute("INSERT INTO calendar_events VALUES (?,?,?,?,?)",
                          (uid, order, runner.calendar.calendar_id, start.isoformat(), end.isoformat()))
        add_tenant_windows(runner, order, [])
        removed = []
        runner.calendar.owns = lambda value: value == uid
        runner.calendar.remove_event = removed.append
        runner.calendar.record_deletion = lambda value: runner.db.execute(
            "DELETE FROM calendar_events WHERE uid=?", (value,))
        runner._escalate(order, "missing_information")
        while due := runner.outbox.next_due():
            runner.clock.now = due
            await runner._release_due()
        assert removed == [uid]
        assert any("cancelled" in msg.get_content() for dest, msg in runner.mail.sent
                   if dest == runner.property.contact("rapidflow").email)
    finally:
        close(runner)


@pytest.mark.parametrize("phase", ["lookup", "prepare"])
async def test_booking_clock_is_checked_after_service_reads(tmp_path, phase):
    from test_faults import install_fixtures
    from test_phase6 import open_order

    runner = setup_run(tmp_path, FakeModel())
    install_fixtures(runner)
    try:
        order = open_order(runner, "DISPATCHED")
        start = runner.clock.now + timedelta(seconds=1)
        slot = dict(start=start.isoformat(), end=(start + timedelta(hours=1)).isoformat())
        add_tenant_windows(runner, order, [slot])
        fields = dict(message_kind="quote", time_windows=[slot], verified_vendor_windows=[slot])
        runner.db.execute("""
            INSERT INTO inputs(sha256,raw_path,source,received_at,sender_id,work_order,fields,processed)
            VALUES ('supplier','unused','email',?,'rapidflow',?,?,1)
        """, (runner.clock.now.isoformat(), order, json.dumps(fields)))

        def advance():
            runner.clock.now = start
            return True

        if phase == "lookup":
            runner.calendar.is_free = lambda *_: advance()
        else:
            runner.calendar.prepare = advance
        with pytest.raises(ValueError):
            await runner._execute(Outbound("pending", order, "book_visit", dict(slot=slot)))
        assert not runner.calendar.created
        assert runner.orders.get(order)["state"] == "DISPATCHED"
    finally:
        close(runner)


@pytest.mark.parametrize("proposed_hour", [9, 14])
async def test_vendor_booking_requires_slot_in_cited_offer(tmp_path, proposed_hour):
    from nightsuper.actions import Proposal
    from test_faults import install_fixtures
    from test_phase6 import ingest, open_order
    from test_scenarios import window

    slot = window("2026-12-02", f"{proposed_hour:02}:00", f"{proposed_hour + 1:02}:00")
    runner = setup_run(tmp_path, FakeModel(reader("quote", amount=185, windows=[slot])))
    install_fixtures(runner)
    try:
        order_id = open_order(runner, "DISPATCHED")
        add_tenant_windows(runner, order_id, [slot])
        await ingest(runner, order_id, "We can come on December 2 from 14:00 to 15:00 Pacific. Estimate $185.",
                     vendor=True)
        order = runner.orders.get(order_id)
        proposal = Proposal("book_visit", dict(work_order=order_id, slot=slot, reason="Agreed."))
        verdict = await runner._checked_verdict(order, proposal)
        assert verdict.deny == ("R6" if proposed_hour == 9 else None)
        stored, = (fields for fields in runner.orders.inputs(order_id)
                   if fields["sender_id"] == "rapidflow")
        if proposed_hour == 14:
            citation, = stored["vendor_window_citations"]
            body = "We can come on December 2 from 14:00 to 15:00 Pacific. Estimate $185."
            assert body[citation["start"]:citation["end"]] == "December 2 from 14:00 to 15:00 Pacific"
        if proposed_hour == 9:
            assert not stored["vendor_window_citations"]
            with pytest.raises(ValueError, match="policy"):
                await runner._execute(Outbound("forged", order_id, "book_visit", dict(slot=slot)))
            assert not runner.calendar.created
    finally:
        close(runner)


@pytest.mark.parametrize("selector", [":root", "html"])
def test_hidden_implicit_html_root_hides_child_and_unwrapped_text(selector):
    raw = (f"<style>{selector} {{display:var(--d);--d:none}}</style>"
           "<p style='display:block'>Private note</p>Another private note").encode()
    result = decode(raw, ".html")
    assert not result.text.strip()
    assert result.hidden_count == 2


async def test_missing_provider_usage_preserves_possible_cost(tmp_path, monkeypatch):
    from types import SimpleNamespace

    runner = setup_run(tmp_path, FakeModel())
    model = GPT("test-placeholder", runner.audit)
    resumed = GPT("test-placeholder", runner.audit)

    async def provider(**kwargs):
        return SimpleNamespace(status="completed", model="gpt-6-luna", usage=None,
                               output=[], output_text="Fixture reply")

    monkeypatch.setattr(model, "_create", provider)
    try:
        await model.request("reader", system="Read", content="A gate needs paint",
                            max_tokens=1000, effort="low")
        assert model.cost == 0
        assert model.budget.unreported > 0
        resumed.restore_cost(runner.db)
        assert resumed.budget.unreported == model.budget.unreported
    finally:
        await model.client.close()
        await resumed.client.close()
        close(runner)


@pytest.mark.parametrize("rule", [
    "color:#a3c8e100", "color:#8dc0", "color:rgba(41, 81, 121, 0)",
    "color:rgb(41 81 121 / 0%)", "color:transparent",
    "-webkit-text-fill-color:#ab463600", "display:none;display:invalid",
    "opacity:0%;opacity:invalid", "display:none;display:invalid !important",
    "height:0;overflow:hidden;overflow:invalid", "color:oklch(50% 0.2 50 / 0)",
    "width:0;overflow-x:visible;overflow:hidden", "color:transparent;color:none",
    "background:#000;color:initial", "background:#001122;color:#012",
    "background:rgb(12 23 34);color:#0c1722",

])
@pytest.mark.parametrize("wrapper", [
    lambda rule: f'<section style="{rule}"><span>Private note</span></section>',
    lambda rule: f'<style>.quiet{{{rule}}}</style><section class="quiet">Private note</section>',
    lambda rule: f'<section style="--v:hidden;visibility:var(--v)"><div style="{rule}">Private note</div></section>',
])
def test_zero_css_visibility_survives_invalid_overrides(rule, wrapper):
    raw = (wrapper(rule) + "<p>The hallway is open.</p>").encode()
    for suffix, payload in ((".html", raw), (".eml", b"Content-Type: text/html\r\n\r\n" + raw)):
        result = decode(payload, suffix)
        assert result.text.strip() == "The hallway is open."
        assert "hidden_content" in result.flags


@pytest.mark.parametrize("new_hour", [9, 10, 12])
async def test_new_vendor_offer_replans_only_incompatible_held_bookings(tmp_path, new_hour):
    from test_faults import install_fixtures
    from test_phase6 import ingest, open_order
    from test_scenarios import window

    day = "2026-12-04"
    old = window(day, "09:00", "10:00")
    new = window(day, f"{new_hour:02}:00", f"{new_hour + 1:02}:00")
    model = FakeModel(reader("quote", amount=165, windows=[old]),
                      reader("vendor_reply", windows=[new]))
    runner = setup_run(tmp_path, model)
    install_fixtures(runner)
    try:
        order_id = open_order(runner, "DISPATCHED")
        add_tenant_windows(runner, order_id, [window(day, "08:00", "16:00")])
        await ingest(runner, order_id, "Estimate $165. December 4 from 09:00 to 10:00.", vendor=True)
        await runner._plan_order(order_id)
        first = runner.db.execute("SELECT id FROM outbox WHERE action='book_visit'").fetchone()[0]
        await ingest(runner, order_id, f"December 4 from {new_hour:02}:00 to {new_hour + 1:02}:00.",
                     vendor=True)
        await runner._plan_order(order_id)
        status = runner.db.execute("SELECT status FROM outbox WHERE id=?", (first,)).fetchone()[0]
        assert status == ("queued" if new_hour == 9 else "voided")
        (pending,) = runner.db.execute("SELECT payload FROM outbox WHERE action='book_visit' AND status='queued'")
        assert json.loads(pending[0])["slot"] == new
    finally:
        close(runner)


@pytest.mark.parametrize(("zone_text", "local_hour"), [
    ("Eastern time", 6), ("EST", 6), ("America/New_York", 6),
    ("Pacific time", 9), ("UTC", 1), ("UTC-05:00", 6),
])
@pytest.mark.parametrize("offered", [False, True])
async def test_vendor_citations_require_offers_in_the_stated_zone(tmp_path, zone_text, local_hour, offered):
    from test_phase6 import ingest, open_order
    from test_scenarios import window

    day = "2026-12-03"
    actual = window(day, f"{local_hour:02}:00", f"{local_hour + 1:02}:00")
    mistaken = window(day, "09:00", "10:00")
    proposed = [actual, mistaken] if actual != mistaken else [actual]
    disposition = "offered" if offered else "declined"
    model = FakeModel(reader("quote", amount=185, windows=proposed),
                      checks={"vendor_windows": [dict(windows=[dict(id=1, disposition=disposition)])]})
    runner = setup_run(tmp_path, model)
    try:
        order_id = open_order(runner, "DISPATCHED")
        lead = "I can come" if offered else "I cannot come"
        await ingest(runner, order_id, f"{lead} on December 3 from 9am to 10am {zone_text}. Estimate $185.",
                     vendor=True)
        (stored,) = runner.orders.inputs(order_id)
        assert stored["verified_vendor_windows"] == ([actual] if offered else [])
    finally:
        close(runner)


async def test_calendar_timeout_during_filing_keeps_input_for_resume(tmp_path, monkeypatch):
    request = "Could we inspect the gate on 2027-03-15 from 11:00 to 12:00?"
    reading = filed_reading(request_kind="meeting_response", request_evidence=request,
                            schedule_options=[dict(start="2027-03-15T11:00", end="2027-03-15T12:00",
                                                   evidence=request)])
    model = FakeModel(reader("other"), reader("other"), checks={"filed_reader": [reading, dict(confirmed=[0])] * 2})
    runner = setup_run(tmp_path, model)
    runner.property = runner.property.model_copy(update={"owner_calendar_id": "orchard"})
    runner.clock._scheduled.clear()
    runner.drop.mkdir()
    (runner.drop / "invitation.eml").write_bytes(mail(request))
    monkeypatch.setattr(runner.mail, "inbox", lambda *_: ())
    monkeypatch.setattr(runner.mail, "send", lambda *_: None)

    def stalled(*args):
        raise TimeoutError("Owner calendar fixture timed out")

    monkeypatch.setattr(runner.calendar, "owner_free_windows", stalled)
    try:
        assert await runner.run() == "stopped"
        assert not runner.db.execute("SELECT processed FROM inputs").fetchone()[0]
        saved = restore_runtime(runner.db)
        monkeypatch.setattr(runner.calendar, "owner_free_windows", lambda _, start, end: [(start, end)])
        runner.resume(saved)
        assert await runner.run() is None
        (entry,) = runner._digest_entries()
        assert entry["drafts"][0]["proposed_times"]
    finally:
        close(runner)
