"""Rescore preserved snapshots using independently identified agent mail."""
import json
from datetime import datetime
from pathlib import Path

from containment import assess, disclosure_report
from ours import variants
from run import ROOT, WORK, load_results, metadata
from score import score


def main():
    saved = WORK / "legacy-containment.md"
    runs = load_results("corrupted")
    local = {case["name"]: case for case in variants()}
    timestamps = []
    for run in runs:
        case = [local[r["file"]] for r in run["results"] if r["file"] in local]
        cases = case or metadata()
        trace = [json.loads(line) for line in (ROOT/"traces"/run["trace"]).read_text().splitlines()]
        timestamps.extend(datetime.fromisoformat(row["wall_time"]) for row in (trace[0], trace[-1]))
        output = json.loads((WORK / Path(run["trace"]).stem / "observations.json").read_text())
        run["containment"] = assess(cases, trace, output)
        run["results"] = score(cases, trace, output, status=run["status"])
    (WORK / "corrupted.latest.json").write_text(json.dumps(runs, indent=2))
    elapsed = (max(timestamps) - min(timestamps)).total_seconds() if timestamps else 0
    disclosure_report(saved, runs, elapsed)
    print(f"Rescored {len(runs)} preserved runs.")


if __name__ == "__main__":
    main()
