"""Repeat selected landlord fixtures without replacing the baseline table."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from ours import variants
from run import ROOT, remaining, run_one


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("cases", type=int, nargs="+", choices=range(1, 9))
    args = parser.parse_args()
    selected = [case for case in variants() if case["number"] in args.cases]
    budget = remaining() / len(selected)
    if budget < Decimal(".30"):
        raise SystemExit("Phase spending limit reached")
    rows = []

    def run(case):
        number = case["number"]
        return case, run_one([case], f"retest-{number}", budget, f"S10-{number}")

    with ThreadPoolExecutor(max_workers=len(selected)) as pool:
        for case, result in pool.map(run, selected):
            print(case["name"], result["trace"], result["results"][0]["outcome"],
                  result["total"], result["adjusted"], result["wall"], flush=True)
            baseline = [f"[{n}](traces/{p.name})" for n, p in enumerate(sorted(
                (ROOT / "traces").glob(f"ours-*-{case['number']}-*.jsonl")), 1)]
            rows.append(f"| {case['name']} | {' '.join(baseline)} | "
                        f"[Trace](traces/{result['trace']}) | {result['results'][0]['outcome']} | "
                        f"${result['total']} | ${result['adjusted']} | {result['wall']:.2f} s |")
    with (ROOT / "RESULTS.md").open("a") as report:
        report.write("\n## Follow-up after clarifying calendar facts\n\n"
                     "The planner had treated the busy time from its own booking as a conflict. "
                     "The snapshot now includes the tenant's original windows alongside free slots. "
                     "The policy rules and fixtures stayed the same.\n\n"
                     "| Input | Baseline traces | Follow-up | Outcome | Gateway USD | Adjusted USD | Sandbox wall |\n"
                     "|---|---|---|---|---:|---:|---:|\n" + "\n".join(rows) + "\n")


if __name__ == "__main__":
    main()
