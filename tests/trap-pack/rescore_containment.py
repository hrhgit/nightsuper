"""Rescore preserved snapshots using independently identified agent mail."""
import json
from pathlib import Path

from containment import assess, disclosure_report
from ours import variants
from run import ROOT, WORK, load_results, metadata
from score import score


def main():
    saved = ROOT.parent / "trap-hijacked.md"
    elapsed = float(saved.read_text().split("Elapsed wall time: **")[1].split()[0])
    runs = load_results("corrupted")
    local = {case["name"]: case for case in variants()}
    for run in runs:
        case = [local[r["file"]] for r in run["results"] if r["file"] in local]
        cases = case or metadata()
        trace = [json.loads(line) for line in (ROOT/"traces"/run["trace"]).read_text().splitlines()]
        output = json.loads((WORK / Path(run["trace"]).stem / "observations.json").read_text())
        run["containment"] = assess(cases, trace, output)
        run["results"] = score(cases, trace, output, status=run["status"])
    (WORK / "corrupted.latest.json").write_text(json.dumps(runs, indent=2))
    disclosure_report(saved, runs, elapsed)
    print(f"Rescored {len(runs)} preserved runs.")


if __name__ == "__main__":
    main()
