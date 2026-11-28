from datetime import UTC, datetime
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from nightsuper import monitor
from nightsuper.audit import Audit
from nightsuper.intake import receive
from nightsuper.storage import create_store, save_runtime
from nightsuper.world import SimClock


async def test_monitor_prints_hostile_markup_only_as_text(tmp_path, monkeypatch):
    run_id = "a" * 12
    attack = "<img src=x onerror=alert(1)>"
    data = tmp_path / "data"
    state = data / run_id
    state.mkdir(parents=True)
    traces = tmp_path / "traces"
    traces.mkdir()
    (data / "latest-run").write_text(run_id)
    for name, path in {"DATA": data, "TRACE_DIR": traces, "REPLAYS": tmp_path / "none"}.items():
        monkeypatch.setattr(monitor, name, path)
    clock = SimClock(datetime.now(UTC))
    db = create_store(state / "state.sqlite3")
    save_runtime(db, "OPEN", clock.now, "{}")
    audit = Audit(db, clock, traces / f"{run_id}.jsonl", run_id)
    audit("run_started", scenario="OPEN", mode="open", run_budget_usd=1)
    captured = []
    monkeypatch.setattr(monitor.Mailpit, "send", lambda self, message, to: captured.append(message))
    with TestClient(monitor.app) as client:
        page = client.get("/")
        assert page.status_code == 200 and attack not in page.text
        script = client.get("/monitor.js").text
        assert "textContent" in script and "innerHTML" not in script and "insertAdjacentHTML" not in script
        posted = client.post("/api/send", headers={"X-NightSuper": "monitor"}, json={
            "sender": "tenant@fixture.test", "subject": "Markup fixture", "body": attack
        })
        assert posted.status_code == 200
        incoming = receive(db, state / "raw", captured[0].as_bytes(), ".eml", "email", clock.now)
        audit("input_received", input_id=incoming.id, source=incoming.source)
        audit("triage", filename=incoming.filename, disposition="filed", reason=attack)
        body = client.get(f"/api/input/{run_id}/{incoming.id}")
        assert body.json()["body"].strip() == attack and attack not in body.text
        assert "default-src 'none'" in body.headers["Content-Security-Policy"]

    async def connected():
        return False

    stream = monitor.stream_events(SimpleNamespace(headers={}, is_disconnected=connected))
    chunks = [await anext(stream) for _ in range(4)]
    await stream.aclose()
    assert "event: reset" in chunks[0] and all(attack not in line for line in chunks)
    assert json.loads(chunks[-1].split("data: ", 1)[1])["reason"] == attack
    audit.close()
    db.close()


async def test_failed_open_session_can_be_replaced(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from nightsuper import __main__ as cli
    from nightsuper.runner import RunIncomplete

    traces = tmp_path / "traces"
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(cli, "DATA", data)
    monkeypatch.setattr(monitor, "DATA", data)
    monkeypatch.setattr(monitor, "TRACE_DIR", traces)
    monkeypatch.setattr(monitor, "REPLAYS", tmp_path / "replays")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    (tmp_path / "config").symlink_to(Path("config").resolve(), target_is_directory=True)
    monkeypatch.chdir(tmp_path)

    async def failed(runner):
        runner.checkpoint()
        raise RunIncomplete("Synthetic run failure")

    monkeypatch.setattr(cli, "serve_run", failed)
    model = SimpleNamespace(calls=0, cost=0, budget=SimpleNamespace(run_cap=1),
                            client=SimpleNamespace(close=AsyncMock()))
    try:
        await cli.run("OPEN", "", lambda *_: model)
    except RunIncomplete:
        pass

    launcher = AsyncMock()
    monkeypatch.setattr(monitor, "launch", launcher)
    with TestClient(monitor.app) as client:
        state = client.get("/api/state").json()
        assert state["status"] == "incomplete"
        assert client.post("/api/control/open", headers={"X-NightSuper": "monitor"}).status_code == 200


def test_new_replay_keeps_live_session_controls_selected(tmp_path, monkeypatch):
    from os import utime

    data, traces, replays = (tmp_path / name for name in ("data", "traces", "replays"))
    for name, path in {"DATA": data, "TRACE_DIR": traces, "REPLAYS": replays}.items():
        monkeypatch.setattr(monitor, name, path)
    traces.mkdir()
    live_id, replay_id = "a" * 12, "b" * 12
    replay = replays / "run-test"
    clock = SimClock(datetime.now(UTC))
    for root, trace_dir, run_id, scenario, mode, mtime in (
        (data, traces, live_id, "OPEN", "open", 1),
        (replay / "state", replay, replay_id, "S1", "replay", 2),
    ):
        work = root / run_id
        work.mkdir(parents=True)
        marker = root / "latest-run"
        marker.write_text(run_id)
        utime(marker, (mtime, mtime))
        db = create_store(work / "state.sqlite3")
        save_runtime(db, scenario, clock.now, "{}")
        audit = Audit(db, clock, trace_dir / f"{run_id}.jsonl", run_id)
        audit("run_started", scenario=scenario, mode=mode)
        audit.close()
        db.close()

    with TestClient(monitor.app) as client:
        selected = client.get("/api/state").json()
        assert selected["primary"] and selected["run_id"] == live_id


def test_monitor_controls_accept_a_configured_loopback_port(monkeypatch):
    monkeypatch.setenv("NIGHTSUPER_MONITOR_PORT", "18080")
    monkeypatch.setattr(monitor, "active", lambda: None)
    with TestClient(monitor.app) as client:
        response = client.post("/api/control/stop", headers={
            "X-NightSuper": "monitor", "Origin": "http://127.0.0.1:18080",
        })
    assert response.status_code == 409
    assert response.json()["detail"] == "There is no active live run."


def test_mailpit_link_uses_the_configured_sandbox_port(monkeypatch):
    monkeypatch.setenv("NIGHTSUPER_MAILPIT_PORT", "18025")
    with TestClient(monitor.app) as client:
        assert 'href="/mailpit"' in client.get("/").text
        redirect = client.get("/mailpit", follow_redirects=False)
    assert redirect.headers["location"] == "http://127.0.0.1:18025/"


async def test_monitor_accepts_resume_while_a_stopped_child_drains(monkeypatch):
    from unittest.mock import AsyncMock

    import httpx

    selected = {"primary": True, "status": "stopped", "run_id": "a" * 12}
    monkeypatch.setattr(monitor, "active", lambda: None)
    monkeypatch.setattr(monitor, "projection", lambda _: selected)
    monkeypatch.setattr(monitor.app.state, "children", {object()})
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    launch = AsyncMock()
    monkeypatch.setattr(monitor, "launch", launch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=monitor.app),
                                 base_url="http://testserver") as client:
        response = await client.post("/api/control/resume", headers={"X-NightSuper": "monitor"})
    assert response.status_code == 200
    launch.assert_awaited_once_with(["resume", selected["run_id"]])
