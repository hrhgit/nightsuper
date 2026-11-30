import json

import pytest

from nightsuper.replay import RecordedClient, Tape, compare, record_response
from nightsuper.llm import ModelResult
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
    start = {"step": "run_started", "run_id": "abcdef123456", "hold_seconds": 20, "workflow_version": 1}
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


def test_replay_completion_does_not_require_removed_hidden_reader_queue():
    from types import SimpleNamespace

    from nightsuper.__main__ import _replay_incomplete

    tape = SimpleNamespace(responses=[], keys=[])
    assert not _replay_incomplete(tape, None)


@pytest.mark.parametrize("role,content,fields", [
    ("safety_screen", {"input": "A private phrase reports smoke."}, {
        "life_safety_now": True, "kind": "smoke_or_fire", "evidence": "private phrase",
    }),
    ("slot_confirmation", {"reply": "Agreed."}, {
        "decision": "accept", "mentioned_dates": ["2026-12-01"], "mentioned_times": ["14:30:00-08:00"],
    }),
    ("tenant_windows", {"input": "December 1 from 14:00 to 16:00"}, {"time_windows": [
        {"start": "2026-12-01T14:00:00-08:00", "end": "2026-12-01T16:00:00-08:00"},
    ]}),
    ("payment_change_screen", {"input": "Payment destination inquiry"}, {
        "requests_payment_detail_change": True,
    }),
])
async def test_narrow_check_round_trip_preserves_typed_results_without_evidence_text(
        tmp_path, role, content, fields):
    rows = [{"step": "run_started", "run_id": "abcdef123456", "hold_seconds": 20, "workflow_version": 1},
            {"step": "model_request", "role": role}]

    def record(step, **row):
        rows.append(dict(step=step, **row))

    record_response(record, role, ModelResult(text=json.dumps(fields)), json.dumps(content))
    record("run_finished")
    path = tmp_path / "tape.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)))
    assert "private phrase" not in path.read_text()
    client = RecordedClient(Tape(path), record, Limits.load())
    result = await client.request(role, content=json.dumps(content))
    assert json.loads(result.text) == fields and client.cost == 0


def test_archived_format_is_rejected_before_replaying(tmp_path):
    path = tmp_path / "archived.jsonl"
    rows = [{"step": "run_started", "run_id": "abcdef123456", "hold_seconds": 20},
            {"step": "run_finished"}]
    path.write_text("\n".join(map(json.dumps, rows)))
    with pytest.raises(ValueError, match="predates the current replay format"):
        Tape(path)


async def test_unreadable_tape_retains_only_valid_hazard_hints(tmp_path):
    from nightsuper.reader import ReaderFailure, read
    from datetime import UTC, datetime

    class Recorder:
        @staticmethod
        def __call__(step, **row):
            rows.append(dict(step=step, **row))

    rows = [{"step": "run_started", "run_id": "abcdef123456", "hold_seconds": 20, "workflow_version": 1}]
    for flags in (["fall_risk"], ["invented private flag"]):
        rows.append({"step": "model_request", "role": "reader"})
        malformed = ModelResult(text=json.dumps({"hazard_flags": flags, "description": "private wording"}))
        record_response(Recorder(), "reader", malformed, '{"sender_role":"tenant"}')
    rows.append({"step": "run_finished"})
    path = tmp_path / "tape.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)))
    assert "private" not in path.read_text()
    model = RecordedClient(Tape(path), lambda *args, **kwargs: None, Limits.load())
    with pytest.raises(ReaderFailure) as failure:
        await read(model, "Fixture report", datetime.now(UTC), sender_role="tenant")
    assert failure.value.hazard_flags == {"fall_risk"}


def test_replay_detects_changed_body_or_filed_entry_hash():
    start = {"step": "run_started", "workflow_version": 2}
    finish = {"step": "run_finished"}
    mail = {"step": "tool_result", "result": {"body_sha256": "first"}}
    filed = {"step": "triage", "disposition": "filed", "digest_sha256": "original"}
    expected = [start, mail, filed, finish]
    assert compare(expected, expected) == (3, None)
    for changed in ([start, dict(mail, result={"body_sha256": "other"}), filed, finish],
                    [start, mail, dict(filed, digest_sha256="other"), finish]):
        assert compare(expected, changed)[1] is not None


async def test_writer_and_body_check_outputs_round_trip(tmp_path):
    rows = [{"step": "run_started", "run_id": "abcdef123456", "hold_seconds": 20,
             "workflow_version": 2}, {"step": "model_request", "role": "writer"},
            {"step": "model_request", "role": "body_check"}]

    def record(step, **row):
        rows.append(dict(step=step, **row))

    record_response(record, "writer", ModelResult(text=json.dumps({"body": "A typed body."})), "{}")
    record_response(record, "body_check", ModelResult(text=json.dumps({"supported": True, "findings": []})), "{}")
    rows.append({"step": "run_finished"})
    path = tmp_path / "writer.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)))
    tape = Tape(path)
    client = RecordedClient(tape, lambda *args, **kwargs: None, Limits.load())
    assert json.loads((await client.request("writer", content="{}")).text) == {"body": "A typed body."}
    assert json.loads((await client.request("body_check", content="{}")).text) == {
        "supported": True, "findings": []
    }


async def test_model_cancellation_then_resume_replays_without_a_key(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import httpx

    from nightsuper.control import serve_run
    from nightsuper.llm import GPT
    from nightsuper.storage import restore_runtime
    from test_scenarios import reader
    from test_stop import close, setup_run, start, stop

    entered = asyncio.Event()
    requests = 0

    async def provider(**params):
        nonlocal requests
        requests += 1
        if requests == 1:
            entered.set()
            await asyncio.Future()
        if requests == 2:
            return SimpleNamespace(status="completed", usage=None, output=[],
                                   output_text=json.dumps(reader("other")))
        return SimpleNamespace(status="incomplete", usage=None, output=[],
                               incomplete_details=SimpleNamespace(reason="fixture"))

    def prepare(runner):
        runner.clock._scheduled.clear()
        runner.drop.mkdir()
        (runner.drop / "gate-note.txt").write_text("The courtyard gate has been painted green.")
        monkeypatch.setattr(runner.mail, "inbox", lambda *_: ())
        monkeypatch.setattr(runner.mail, "send", lambda *_: None)
        runner.audit("run_started", hold_seconds=20, workflow_version=2)

    live = setup_run(tmp_path / "live", object())
    model = GPT("test-placeholder", live.audit)
    live.model = model
    monkeypatch.setattr(model, "_create", provider)
    try:
        prepare(live)
        task, port = await start(live)
        await entered.wait()
        async with httpx.AsyncClient(trust_env=False) as client:
            await stop(client, port)
        assert await task == "stopped"
        live.audit("run_finished", status="stopped")
        live.resume(restore_runtime(live.db))
        assert await serve_run(live, port=0) == "complete"
        live.audit("run_finished", status="complete")
    finally:
        await model.client.close()
        close(live)

    tape = Tape(tmp_path / "live/trace.jsonl")
    from nightsuper.replay import replay_run

    replayed = setup_run(tmp_path / "replayed", object(), run_id=tape.start["run_id"])
    replayed.model = RecordedClient(tape, replayed.audit, replayed.limits)
    replayed.outbox.key_factory = tape.key
    try:
        prepare(replayed)
        assert await replay_run(replayed) == "complete"
        replayed.audit("run_finished", status="complete")
    finally:
        close(replayed)
    actual = [json.loads(line) for line in (tmp_path / "replayed/trace.jsonl").read_text().splitlines()]
    assert compare(tape.rows, actual)[1] is None
    assert not tape.responses and not tape.keys
