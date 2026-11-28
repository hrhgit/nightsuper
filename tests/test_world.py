from datetime import datetime, timedelta
from pathlib import Path

import pytest

from nightsuper.world import Property, Script, SimClock, load_scenario, read_yaml


def test_clock_jumps_and_keeps_tie_order():
    start = datetime.fromisoformat("2026-11-28T02:07-08:00")
    clock = SimClock(start)
    clock.schedule(start + timedelta(minutes=20), "one")
    clock.schedule(start + timedelta(minutes=20), "two")
    clock.schedule(start + timedelta(minutes=40), "later")
    assert not list(clock.ready())
    assert clock.jump(start + timedelta(minutes=10))
    assert not list(clock.ready())
    assert clock.jump()
    assert list(clock.ready()) == ["one", "two"]
    assert clock.jump()
    assert list(clock.ready()) == ["later"]
    assert not clock.jump()


def test_load_s1_and_react_to_matching_deliveries_once():
    property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
    scenario = load_scenario(Path("scenarios"), "S1", property_)
    clock = SimClock(scenario.starts_at)
    script = Script(scenario, clock)
    assert [delivery.id for delivery, _ in clock.ready()] == ["ceiling-voicemail"]
    script.sent("dispatch", "rapidflow", "WO-fixture")
    assert not clock.jump()
    script.sent("dispatch", "northside", "WO-fixture")
    script.sent("dispatch", "northside", "WO-fixture")
    assert [(delivery.id, ref) for delivery, ref in clock.ready()] == [
        ("northside-offer", "WO-fixture")
    ]
    assert not clock.jump()
    with pytest.raises(ValueError, match="Unknown scenario"):
        load_scenario(Path("scenarios"), "../S1", property_)
