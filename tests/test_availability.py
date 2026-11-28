from datetime import datetime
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
def test_corroborates_explicit_tenant_windows(text):
    valid, shifted = map(Window.model_validate, (VALID, SHIFTED))
    assert corroborate_windows(text, NOW, [valid, shifted]) == [valid]


@pytest.mark.parametrize("text", [
    "I can be home in the morning.",
    "February 30, 2027 from 10:00 to noon Pacific.",
    "Today from 12:00 until 10:00 Pacific.",
    "February 16 from 10:00 until noon Eastern.",
    "Tomorrow from 10:00 to noon Pacific.",
])
def test_unclear_wrong_date_or_other_zone_cannot_establish_a_window(text):
    assert corroborate_windows(text, NOW, [Window.model_validate(VALID)]) == []


async def test_shifted_structured_window_does_not_reach_work_order(tmp_path):
    reader = FakeModel({**READING, "hazard_flags": [], "time_windows": [SHIFTED]})
    runner = setup_run(tmp_path, reader)
    runner.clock.now = NOW
    try:
        await runner._intake(
            b"From: tenant-2a@maple-street.test\nSink needs repair. Today from 10:00 to noon Pacific.",
            ".txt", "drop",
        )
        saved = json.loads(runner.db.execute("SELECT fields FROM inputs").fetchone()[0])
        assert saved["time_windows"] == [] and saved["needs_clarification"]
        events = [json.loads(row[0]) for row in runner.db.execute(
            "SELECT data FROM events WHERE kind='tenant_windows_unverified'")]
        assert len(events) == 1 and events[0]["rule_ids"] == ["R6"]
    finally:
        close(runner)
