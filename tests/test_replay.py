import json

import pytest

from nightsuper.replay import RecordedClient, Tape, compare
from nightsuper.policy import Limits


async def test_editing_the_recorded_booking_is_the_first_replay_divergence(tmp_path):
    args = {"work_order": "WO-abcdef123456-1", "slot": {
        "start": "2026-12-01T10:00:00-08:00", "end": "2026-12-01T11:00:00-08:00"
    }, "reason": "Visit agreed."}
    expected = {"step": "planner_proposal", "action": "book_visit",
                "arguments": {key: value for key, value in args.items() if key != "reason"},
                "reason": args["reason"]}
    changed = json.loads(json.dumps(args))
    changed["slot"]["start"] = "2026-12-01T10:30:00-08:00"
    start = {"step": "run_started", "run_id": "abcdef123456", "hold_seconds": 20}
    request = {"step": "model_request", "role": "planner"}
    response = {"step": "model_response", "role": "planner", "failure": None,
                "calls": [{"name": "book_visit", "arguments": changed}]}
    last = {"step": "run_finished", "status": "complete"}
    path = tmp_path / "tape.jsonl"
    path.write_text("\n".join(map(json.dumps, [start, request, response, expected, last])))
    client = RecordedClient(Tape(path), lambda *args, **kwargs: None, Limits.load())
    result = await client.request("planner", content="{}")
    proposed = {**expected, "arguments": dict(result.calls[0].arguments)}
    proposed["arguments"].pop("reason")
    count, diff = compare([expected, last], [proposed, last])
    assert count == 0 and diff == (expected, proposed)
    assert client.cost == 0


def test_legacy_trace_without_recorded_outputs_is_rejected(tmp_path):
    path = tmp_path / "legacy.jsonl"
    path.write_text('{"step":"run_started","run_id":"abcdef123456"}\n{"step":"run_finished"}\n')
    with pytest.raises(ValueError, match="settings"):
        Tape(path)
