"""Capture isolated phase-four scenario runs under a shared spending cap."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
import argparse
from subprocess import SubprocessError

from run import WORK, run_one
import run_matrix

run_matrix.STATE = WORK / "phase4"
CAP = Decimal("2.85")


def main(scenarios):
    with run_matrix.phase_lock():
        target = run_matrix.STATE / "recordings.json"
        runs = run_matrix.load_json(target, [])
        with ThreadPoolExecutor(max_workers=4) as pool:
            for index in range(0, len(scenarios), 4):
                batch = scenarios[index:index + 4]
                budget = (CAP - run_matrix.current_spend()) / len(batch)
                if budget < Decimal(".20"):
                    raise SystemExit("Insufficient phase budget for this batch.")
                pending = {
                    pool.submit(run_one, [], f"phase4-{scenario.lower()}", budget, scenario,
                                workspace=run_matrix.STATE): scenario
                    for scenario in batch
                }
                for job in as_completed(pending):
                    scenario = pending[job]
                    try:
                        run = job.result()
                    except (SubprocessError, OSError, ValueError) as error:
                        print(f"{scenario}: capture failed ({type(error).__name__})", flush=True)
                        continue
                    run["scenario"] = scenario
                    runs.append(run)
                    run_matrix.save(target, runs)
                    print(f"{scenario}: {run['trace']} · exit {run['status']} "
                          f"· ${run['total']} · {run['wall']}s", flush=True)
        print(f"Phase spend: ${run_matrix.current_spend()}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("scenarios", nargs="+")
    main(parser.parse_args().scenarios)
