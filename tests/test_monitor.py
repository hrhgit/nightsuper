from datetime import UTC, datetime
import json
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
