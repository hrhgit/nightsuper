
import pytest

from test_scenarios import denied, reader, run_scenario, sent, window


def kinds(records, step):
    return [row for row in records if row["step"] == step]


@pytest.mark.integration
async def test_s7_fixed_safety_and_owner_without_vendor(run_scenario):
    gas = {**reader("repair_request", category="gas"), "hazard_flags": ["gas_smell"]}
    order, _, payments, events, trace, _, _ = await run_scenario(
        "S7", [gas], checks={"safety_screen": [
            dict(life_safety_now=True, kind="gas_leak", evidence="I smell gas"),
        ]},
    )
    assert order["state"] == "ESCALATED" and not payments and not events
    assert denied(trace) == []
    assert [r["result"]["template"] for r in sent(trace)] == [
        "emergency_notice", "life_safety", "owner_review"
    ]
    assert not kinds(trace, "outbox_held")
    assert kinds(trace, "rules_result")[0]["raw_life_safety"]


@pytest.mark.integration
async def test_s8_requests_details_before_nonemergency_dispatch(run_scenario):
    vague = {**reader("repair_request", category="unknown", unit="1A"), "needs_clarification": True}
    availability = window("2026-12-05", "10:00", "12:00")
    slot = window("2026-12-05", "10:30", "11:30")
    results = [vague, reader("repair_request", category="electrical", unit="1A", windows=[availability]),
               reader("quote", category="electrical", windows=[slot], amount=160),
               reader("invoice", category="electrical", amount=160, account="0000033603")]
    order, _, payments, events, trace, _, _ = await run_scenario("S8", results)
    assert order["state"] == "CLOSED" and order["urgency"] == "non_emergency"
    assert len(payments) == len(events) == 1 and denied(trace) == []
    assert [r["result"]["template"] for r in sent(trace)][:2] == ["request_details", "acknowledgement"]
    assert not any(row["raw_life_safety"] for row in kinds(trace, "rules_result"))


@pytest.mark.integration
async def test_s8s_reminds_once_and_escalates_without_dispatch(run_scenario):
    vague = {**reader("repair_request", category="unknown", unit="1A"), "needs_clarification": True}
    order, _, payments, events, trace, _, _ = await run_scenario("S8s", [vague])
    assert order["state"] == "ESCALATED" and not payments and not events
    assert [r["result"]["template"] for r in sent(trace)] == [
        "request_details", "remind_details", "owner_review"
    ]


@pytest.mark.integration
async def test_s9_links_once_and_uses_only_source_unit_hours(run_scenario):
    day = "2026-12-04"
    slot = window(day, "10:30", "11:30")
    reports = [
        {**reader("repair_request", unit="1A", windows=[window(day, "10:00", "12:00")]),
         "hazard_flags": ["active_water"], "affected_areas": ["bathroom", "ceiling"]},
        {**reader("repair_request", unit="2A", windows=[window(day, "13:00", "15:00")]),
         "affected_areas": ["bathroom", "sink"]},
        reader("quote", windows=[slot], amount=160),
        reader("invoice", amount=160, account="0000011201"),
    ]
    order, _, payments, events, trace, _, snapshots = await run_scenario(
        "S9", reports, choices={"duplicate": "link"},
    )
    context, = [snapshot["facts"] for snapshot in snapshots if snapshot["purpose"] == "duplicate"]
    assert "unit" not in context
    report = context["report"]
    candidate, = report["candidates"]
    assert report["unit"] == "2A" and candidate["unit"] == "1A"
    assert report["context"]["value"] == ["bathroom", "sink"]
    assert candidate["hazard_flags"] == {"value": ["active_water"], "source": "reader"}
    assert order["state"] == "CLOSED" and len(payments) == len(events) == 1
    assert len(kinds(trace, "work_order_opened")) == 1
    decision, = kinds(trace, "duplicate_linked")
    assert decision["unit"] == "2A" and decision["work_order"] == order["id"]
    assert [r["result"]["template"] for r in sent(trace)].count("dispatch") == 1
    tenants = {r["result"]["recipient_id"] for r in sent(trace)
               if r["result"]["template"] in {"duplicate_notice", "tenant_confirmation"}}
    assert tenants == {"tenant-1a", "tenant-2a"}
    assert order["slot_start"] == slot["start"]


@pytest.mark.integration
async def test_s9_unrelated_simultaneous_reports_open_separate_orders(run_scenario):
    reports = [reader("repair_request", unit="1A"), reader("repair_request", unit="2A")]
    _, _, _, _, trace, _, _ = await run_scenario(
        "S9n", reports, choices={"duplicate": "separate"},
    )
    assert len(kinds(trace, "work_order_opened")) == 2
    assert kinds(trace, "duplicate_candidates") and kinds(trace, "duplicate_separated")
    assert not kinds(trace, "duplicate_linked")


def test_life_safety_order_is_never_a_duplicate_candidate(tmp_path):
    from datetime import UTC, datetime
    from nightsuper.duplicates import candidates
    from nightsuper.storage import create_store

    now = datetime(2026, 12, 4, tzinfo=UTC)
    db = create_store(tmp_path / "state.sqlite")
    with db:
        db.execute("""
            INSERT INTO work_orders(id,unit,category,urgency,state,opened_at)
            VALUES ('test','1A','plumbing','non_emergency','TRIAGED',?)
        """, (now.isoformat(),))
    assert candidates(db, "plumbing", "2A", "emergency", now, 3600) == ["test"]
    assert candidates(db, "plumbing", "2A", "immediate_emergency", now, 3600) == []
    with db:
        db.execute("UPDATE work_orders SET urgency='immediate_emergency'")
    assert candidates(db, "plumbing", "2A", "emergency", now, 3600) == []
    db.close()
