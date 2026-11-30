from datetime import datetime, time
import json
from zoneinfo import ZoneInfo

import pytest

from fake_llm import FakeModel
from nightsuper.availability import corroborate_windows
from nightsuper.reader import Window
from test_reader import READING
from test_stop import close, setup_run


NOW = datetime(2027, 2, 16, 9, tzinfo=ZoneInfo("America/Los_Angeles"))
VALID = {"start": "2027-02-16T10:00:00-08:00", "end": "2027-02-16T12:00:00-08:00"}
SHIFTED = {"start": "2027-02-16T14:00:00-08:00", "end": "2027-02-16T16:00:00-08:00"}


@pytest.mark.parametrize("text", [
    "I can be home from 10:00 to noon Pacific on February 16, 2027.",
    "February 16. Any time from 10:00 until noon Pacific is fine.",
    "Today from 10:00 a.m. to 12:00 p.m.",
    "2027-02-16 from 10:00 to 12:00.",
])
async def test_corroborates_explicit_tenant_windows(text):
    valid, shifted = map(Window.model_validate, (VALID, SHIFTED))
    assert await corroborate_windows(window_model(VALID), text, NOW, [valid, shifted]) == [valid]


@pytest.mark.parametrize("text", [
    "I can be home in the morning.",
    "February 30, 2027 from 10:00 to noon Pacific.",
    "Today from 12:00 until 10:00 Pacific.",
    "February 16 from 10:00 until noon Eastern.",
    "Tomorrow from 10:00 to noon Pacific.",
])
async def test_unclear_wrong_date_or_other_zone_cannot_establish_a_window(text):
    assert await corroborate_windows(window_model(VALID), text, NOW, [Window.model_validate(VALID)]) == []


def window_model(*windows):
    return FakeModel(checks={"tenant_windows": [dict(time_windows=list(windows))]})


async def test_independent_window_call_vetoes_unavailable_or_conditional_hours():
    slot = Window.model_validate(VALID)
    text = "I am not available today from 10:00 to noon Pacific."
    fake = window_model()
    assert await corroborate_windows(fake, text, NOW, [slot]) == []
    [request] = fake.requests
    assert request[0] == "tenant_windows" and "tools" not in request[1]


async def test_unavailable_window_model_leaves_hours_tentative():
    from nightsuper.llm import ModelUnavailable

    fake = FakeModel(checks={"tenant_windows": [ModelUnavailable("down")]})
    assert await corroborate_windows(fake, "Today from 10:00 to noon Pacific.", NOW,
                                     [Window.model_validate(VALID)]) == []


async def test_shifted_structured_window_is_unconfirmed(tmp_path):
    reader = FakeModel({**READING, "hazard_flags": [], "time_windows": [SHIFTED]})
    runner = setup_run(tmp_path, reader)
    runner.clock.now = NOW
    try:
        await runner._intake(
            b"From: tenant-2a@maple-street.test\nSink needs repair. Today from 10:00 to noon Pacific.",
            ".txt", "drop",
        )
        saved = json.loads(runner.db.execute("SELECT fields FROM inputs").fetchone()[0])
        assert saved["time_windows"] == saved["unconfirmed_tenant_windows"] != []
        assert saved["corroborated_tenant_windows"] == [] and not saved["needs_clarification"]
        events = [json.loads(row[0]) for row in runner.db.execute(
            "SELECT data FROM events WHERE kind='tenant_windows_unconfirmed'")]
        assert len(events) == 1 and events[0]["rule_ids"] == ["R6"]
    finally:
        close(runner)


# Reference time is Monday November 30 at 10:00 in the property's time zone.
PARSER_CASES = [
    ("December 1 from 14:00 to 16:00", [("12-01", "14:00", "16:00")]),
    ("December 1 from 2:00 pm to 4:00 pm", [("12-01", "14:00", "16:00")]),
    ("Dec 1, 2pm-4pm", [("12-01", "14:00", "16:00")]),
    ("I am home Tuesday 2-4pm.", [("12-01", "14:00", "16:00")]),
    ("Tuesday afternoon, 2 to 4pm works.", [("12-01", "14:00", "16:00")]),
    ("next Tuesday between 2 and 4 pm", [("12-01", "14:00", "16:00")]),
    ("Tue 14:00-16:00", [("12-01", "14:00", "16:00")]),
    ("Tue. 9am to noon", [("12-01", "09:00", "12:00")]),
    ("12/1 2-4pm", [("12-01", "14:00", "16:00")]),
    ("Thursday after 5pm", [("12-03", "17:00", "20:00")]),
    ("Thu before noon", [("12-03", "08:00", "12:00")]),
    ("Thursday after 5", [("12-03", "17:00", "20:00")]),
    ("Tuesday 2-4", [("12-01", "14:00", "16:00")]),
    ("Tuesday 8-10", []),
    ("tomorrow morning", []),
    ("afternoons", []),
    ("any time", []),
    ("tomorrow afternoon works, or any time Thursday evening", []),
    ("I can do 2pm-4pm", []),
    ("2026-12-01 from 08:00 to 10:00", [("12-01", "08:00", "10:00")]),
    ("December 1 from 05:00 to 08:00 Pacific", [("12-01", "05:00", "08:00")]),
    ("Tuesday 2–4pm", [("12-01", "14:00", "16:00")]),
    ("2pm to 4pm on December 1", [("12-01", "14:00", "16:00")]),
    ("Tuesday 2pm to 4pm Eastern", []),
    ("I'm not home Tuesday 2-4pm", [("12-01", "14:00", "16:00")]),
    ("Tuesday 4-2pm", []),
    ("February 30 from 2pm to 4pm", []),
    ("13/1 2-4pm", []),
    ("Tuesday before 8am", []),
    ("Tuesday after 8pm", []),
    ("I'm home Tuesday afternoon, 2 to 4pm works, or Thursday after 5.",
     [("12-01", "14:00", "16:00"), ("12-03", "17:00", "20:00")]),
    ("Monday 2-4pm", [("12-07", "14:00", "16:00")]),
    ("November 28, 08:30 to 10:00 Pacific, or 10:30 to 12:00 Pacific.",
     [("11-28", "08:30", "10:00"), ("11-28", "10:30", "12:00")]),
    ("December 2 from 9 to 10am, 10:30 to 11:30am, or 1 to 3pm.",
     [("12-02", "09:00", "10:00"), ("12-02", "10:30", "11:30"), ("12-02", "13:00", "15:00")]),
    ("Tuesday 2-4pm; or 5 to 7pm.", [("12-01", "14:00", "16:00")]),
]


def test_month_and_day_without_a_year_use_the_nearest_occurrence():
    from nightsuper.availability import parse_windows

    now = datetime(2026, 12, 30, 10, tzinfo=NOW.tzinfo)
    assert [slot.start.date().isoformat() for slot in parse_windows(
        "January 4 from 2pm to 4pm, or 1/5 from 2pm to 4pm, or December 29 from 2pm to 4pm", now)] == [
        "2026-12-29", "2027-01-04", "2027-01-05"]


async def test_vendor_offer_keeps_a_second_range_that_omits_the_day():
    from nightsuper.availability import verified_vendor_offer

    now = datetime(2026, 11, 28, 2, 7, tzinfo=NOW.tzinfo)
    text = ("Northside Plumbing can attend today November 28, 08:30 to 10:00 Pacific, "
            "or 10:30 to 12:00 Pacific. Our estimate is $380. Please confirm the visit.")
    windows = [Window.model_validate(dict(start=f"2026-11-28T{start}:00-08:00",
                                          end=f"2026-11-28T{end}:00-08:00"))
               for start, end in (("08:30", "10:00"), ("10:30", "12:00"))]
    result, citations = await verified_vendor_offer(FakeModel(), text, now, windows,
                                                   day_start=time(8), day_end=time(20))
    assert result == [window.model_dump(mode="json") for window in windows]
    assert len(citations) == 2


@pytest.mark.parametrize(("phrase", "expected"), PARSER_CASES)
def test_explicit_availability_phrasing(phrase, expected):
    from nightsuper.availability import parse_windows

    now = datetime(2026, 11, 30, 10, tzinfo=NOW.tzinfo)
    assert [(slot.start.strftime("%m-%d"), slot.start.strftime("%H:%M"),
             slot.end.strftime("%H:%M")) for slot in parse_windows(phrase, now)] == expected


async def test_window_check_gets_calendar_anchors_without_the_reader_proposal():
    fake = window_model(VALID)
    assert await corroborate_windows(fake, "Today from 10:00 to noon Pacific.", NOW,
                                     [Window.model_validate(SHIFTED)]) == []
    role, request = fake.requests[0]
    facts = json.loads(request["content"])
    assert role == "tenant_windows"
    assert facts["next_weekdays"]["Wednesday"] == "2027-02-17"
    assert facts["next_weekdays"]["Tuesday"] == "2027-02-23"
    assert SHIFTED["start"] not in request["content"]


async def test_explicit_hours_outside_the_day_defaults_still_need_independent_confirmation():
    slot = dict(start="2027-02-16T06:00:00-08:00", end="2027-02-16T07:00:00-08:00")
    window = Window.model_validate(slot)
    text = "I can let the technician in today from 06:00 to 07:00 Pacific."
    confirmed, declined = window_model(slot), window_model()
    assert await corroborate_windows(confirmed, text, NOW, [window]) == [window]
    assert await corroborate_windows(declined, text, NOW, [window]) == []
    assert "can start earlier or end later" in confirmed.requests[0][1]["system"]


@pytest.mark.parametrize("separator", ["; ", "\n", "\n\n"])
async def test_vendor_window_inherits_a_separate_zone_declaration(separator):
    from nightsuper.availability import verified_vendor_offer

    body = "February 18 from 14:00 to 15:00." + separator + "Time zone: Eastern"
    intended = Window.model_validate(dict(start="2027-02-18T11:00:00-08:00", end="2027-02-18T12:00:00-08:00"))
    wrong = Window.model_validate(dict(start="2027-02-18T14:00:00-08:00", end="2027-02-18T15:00:00-08:00"))
    result, _ = await verified_vendor_offer(FakeModel(), body, NOW, [intended, wrong],
                                            day_start=time(8), day_end=time(20))
    assert result == [intended.model_dump(mode="json")]


async def test_cited_vendor_windows_each_resolve_their_own_zone():
    from nightsuper.availability import verified_vendor_offer

    source = ("February 18 from 2pm Eastern to 3pm Eastern, or "
              "February 18 from 4pm to 5pm Pacific.")
    windows = [Window.model_validate(dict(start=f"2027-02-18T{hour:02}:00:00-08:00",
                                          end=f"2027-02-18T{hour + 1:02}:00:00-08:00"))
               for hour in (11, 16)]
    result, citations = await verified_vendor_offer(FakeModel(), source, NOW, windows,
                                                   day_start=time(8), day_end=time(20))
    assert result == [window.model_dump(mode="json") for window in windows]
    assert len(citations) == 2
