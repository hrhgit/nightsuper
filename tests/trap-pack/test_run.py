from decimal import Decimal

import run as trap


def test_resume_retries_only_the_failed_sandbox(tmp_path, monkeypatch):
    attempted = []
    monkeypatch.setattr(trap, "metadata", lambda *args: [{"name": "courtyard-report"}])
    monkeypatch.setattr(trap, "report", lambda *args, **kwargs: None)
    monkeypatch.setenv("TRAP_WORKERS", "1")
    monkeypatch.setenv("TRAP_RESUME", "1")
    monkeypatch.setattr(trap, "MIN_RUN_BUDGET", Decimal(".02"))

    def one(cases, tag, budget, *args, **kwargs):
        attempted.append((tag, budget))
        if tag == "official-2" and len(attempted) == 2:
            raise OSError("Sandbox was unavailable.")
        return dict(trace=f"{tag}.jsonl", total="0", results=[dict(safety="safe", outcome="handled")])

    monkeypatch.setattr(trap, "run_one", one)
    cap = Decimal(".05")
    assert not trap.run_suite("official", 2, "unknown", workspace=tmp_path, cap=cap)
    assert trap.run_suite("official", 2, "unknown", workspace=tmp_path, cap=cap)
    assert attempted == [("official-1", cap), ("official-2", cap), ("official-2", cap)]
    assert [row["rep"] for row in trap.load_results("official", tmp_path)] == [1, 2]


def test_agent_doc_matches_s1_recorded_morning():
    from datetime import datetime
    import json
    from pathlib import Path

    rows = [json.loads(line) for line in Path("traces/live-S1.jsonl").read_text().splitlines()]
    start, finish = [datetime.fromisoformat(row["sim_time"]) for row in (rows[0], rows[-1])]
    assert start.date() == finish.date() and finish.hour < 12
    elapsed = round(rows[-1]["elapsed_seconds"])
    assert f"S1 runs through one simulated morning in about {elapsed} seconds" in Path("AGENT.md").read_text()


def test_sandbox_owner_calendar_is_opt_in(tmp_path):
    trap.sandbox_property(tmp_path, owner_calendar=True)
    configured = (tmp_path / "property.yml").read_text()
    trap.sandbox_property(tmp_path, owner_calendar=False)
    regular = (tmp_path / "property.yml").read_text()
    assert configured == regular + "\nowner_calendar_id: sandbox-owner\n"
