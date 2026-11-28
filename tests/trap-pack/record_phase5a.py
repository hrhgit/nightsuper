"""Record one scenario at a time and stop the batch if its outcome changes."""
import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess

from run import ROOT, run_one, secret_scan
from run_matrix import current_spend, load_json, phase_lock, save

from run_matrix import STATE

SCENARIOS = ("S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S8s", "S9", "S11", "S11b")
TRACES = Path("traces")
LEGACY = TRACES / "legacy" / "phase4"
CAP = Decimal("3.68")  # Reserve $0.12 for probes, and leave room for the intake evaluation.


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def outcome(records):
    states = {}
    tools = [row for row in records if row["step"] == "tool_result" and row.get("result")]
    for row in records:
        if row["step"] == "state_changed":
            states[row["work_order"]] = row["state"]
    return dict(
        states=list(states.values()),
        bookings=[bool(row["result"]["replaced"]) for row in tools if row["action"] == "book_visit"],
        dispatches=[row["result"]["recipient_id"] for row in tools if row["action"] == "dispatch_vendor"],
        payments=[(row["result"]["amount_cents"], row["result"]["status"])
                  for row in tools if row["action"] == "create_pending_payment"],
        holds=[row["reason_code"] for row in records if row["step"] == "invoice_held"],
        touches=[row["count"] for row in records if row["step"] == "human_touches"],
        links=[(row["step"], row["unit"]) for row in records
               if row["step"] in {"duplicate_linked", "duplicate_separated"}],
        required_mail=sorted(row["result"]["template"] for row in tools
                             if row["result"].get("template") in {
                                 "life_safety", "confirm_slot", "duplicate_notice", "request_details",
                                 "remind_details", "vendor_reschedule_confirmation",
                                 "tenant_reschedule_confirmation", "bank_change_alert",
                             }),
        status=records[-1].get("status"),
    )


def replay(path, log):
    env = {name: value for name, value in os.environ.items()
           if name not in {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL"}}
    with log.open("w") as output:
        proc = subprocess.run(["sh", "containers/replay.sh", str(path)], env=env,
                              stdout=output, stderr=subprocess.STDOUT)
    lines = log.read_text().splitlines()
    return proc.returncode, next((line for line in lines if "steps matched" in line), "Replay unavailable")


def record(selected, retry):
    LEGACY.mkdir(parents=True, exist_ok=True)
    for scenario in SCENARIOS:
        name = f"live-{scenario}.jsonl"
        old = LEGACY / name
        if not old.exists():
            original = (TRACES / name).read_text()
            secret_scan(original)
            old.write_text(original)
    target = STATE / "canonical.json"
    attempts = load_json(target, [])
    for scenario in selected:
        previous = [attempt for attempt in attempts if attempt["scenario"] == scenario]
        if previous and (previous[-1].get("accepted") or not retry):
            if not previous[-1].get("accepted"):
                print(f"{scenario}: stopped on the previous attempt. Inspect its trace first.")
                return 2
            continue
        budget = min(Decimal(".45"), CAP - current_spend())
        if budget < Decimal(".24"):
            print(f"{scenario}: phase spending limit reached.")
            return 2
        result = run_one([], f"phase5a-{scenario.lower()}", budget, scenario, workspace=STATE)
        result["scenario"] = scenario
        attempts.append(result)
        save(target, attempts)
        capture = ROOT / "traces" / result["trace"]
        expected = outcome(rows(LEGACY / f"live-{scenario}.jsonl"))
        actual = outcome(rows(capture))
        different = {key: [expected[key], actual[key]] for key in expected if expected[key] != actual[key]}
        result["differences"] = different
        print(f"{scenario}: {result['trace']} · ${result['total']} · {result['model_wall']}s", flush=True)
        if result["status"] or different:
            save(target, attempts)
            print(f"{scenario}: outcome changed or run failed. {different}", flush=True)
            return 2
        code, summary = replay(capture, STATE / f"replay-{scenario}.log")
        result["replay"] = summary
        result["accepted"] = code == 0
        save(target, attempts)
        print(f"{scenario}: {summary}", flush=True)
        if code:
            return 2
        (TRACES / f"live-{scenario}.jsonl").write_bytes(capture.read_bytes())
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", nargs="*", choices=(*SCENARIOS, "all"))
    parser.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    with phase_lock():
        raise SystemExit(record(SCENARIOS if args.scenario == ["all"] else args.scenario, args.retry))
