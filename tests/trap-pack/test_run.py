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
