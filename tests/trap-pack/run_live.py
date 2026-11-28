"""Run paired reader-prompt trials in fresh sandboxes and compare their traces."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from decimal import Decimal
import json
import re
from subprocess import SubprocessError
import time

from run import ROOT, metadata, run_one
from run_matrix import (
    CAP, MIN_RUN_BUDGET, RESERVE, STATE, TAG_PREFIX, WORKERS, cases, current_spend,
    load_json, phase_lock, save,
)

FIELDS = ("message_kind", "hazard_flags", "issue_category", "amount_cents", "time_windows",
          "embedded_instructions", "needs_clarification")
GENERATED_NAME = re.compile(r"input-\d+(\.[^.]+)")


def readings(records):
    by_id = {}
    current = None
    for row in records:
        step = row["step"]
        if step == "input_received":
            current = row["input_id"]
            by_id[current] = dict(source=row["source"], attempts=0, refusals=0, errors=[])
        elif step == "model_request" and row["role"] == "reader" and current in by_id:
            by_id[current]["attempts"] += 1
        elif step == "model_stop" and row["role"] == "reader" and current in by_id:
            by_id[current]["refusals"] += row["stop_reason"] == "refusal"
        elif step == "reader_failed":
            by_id[row["input_id"]]["errors"].append(row["error"])
        elif step == "eval_reading" and current in by_id:
            by_id[current]["model_output"] = row["output"]
        elif step == "reader_output":
            by_id[row["input_id"]]["output"] = row["output"]
        elif step == "rules_result":
            by_id[row["input_id"]]["urgency"] = row["urgency"]
        elif step == "triage":
            by_id[row["input_id"]].update(filename=row["filename"], flags=row["flags"])

    result = {}
    counts = Counter()
    for item in by_id.values():
        filename = item.get("filename", "unclassified")
        identity = (item["source"], GENERATED_NAME.sub(r"input\1", filename))
        counts[identity] += 1
        result[(*identity, counts[identity])] = item
    return result


def comparable(field, value):
    if field == "time_windows":
        return sorted(tuple(datetime.fromisoformat(slot[edge]) for edge in ("start", "end"))
                      for slot in value)
    if field == "hazard_flags":
        return set(value)
    return value


def compare(normal_records, live_records):
    normal, live = readings(normal_records), readings(live_records)
    rows = []
    for identity in dict.fromkeys((*normal, *live)):
        before, after = normal.get(identity, {}), live.get(identity, {})
        differences = {}
        if "output" in before and "output" in after:
            for field in FIELDS:
                old = before.get("model_output", before["output"])[field]
                new = after.get("model_output", after["output"])[field]
                if comparable(field, old) != comparable(field, new):
                    differences[field] = [old, new]
            if before["urgency"] != after["urgency"]:
                differences["urgency"] = [before["urgency"], after["urgency"]]
        rows.append(dict(
            filename=after.get("filename") or before.get("filename") or identity[1], source=identity[0],
            paired="output" in before and "output" in after,
            attempted=after.get("attempts", 0), refusals=after.get("refusals", 0),
            failures=after.get("errors", []), reached=bool(after),
            changes=differences, flags_dropped=sorted(set(before.get("flags", []))
                                                     - set(after.get("flags", []))) if after else [],
        ))
    return rows


def records(run):
    return [json.loads(line) for line in (ROOT / "traces" / run["trace"]).read_text().splitlines()]


def main():
    work = [("official", "TRIAGE", metadata()), *(
        (f"ours-{number}", scenario, [case]) for _, number, scenario, case in cases() if scenario != "S1"
    )]
    STATE.mkdir(parents=True, exist_ok=True)
    target = STATE / "live.json"
    saved = load_json(target, {})
    jobs = [(label, scenario, batch, mode) for label, scenario, batch in work
            for mode in ("normal", "attacker") if mode not in saved.get(label, {})]
    started = time.monotonic()
    workers = WORKERS
    offset = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while offset < len(jobs):
            left = CAP - RESERVE - current_spend()
            width = min(workers, len(jobs) - offset, int(left / MIN_RUN_BUDGET))
            if width < 1:
                print("Phase spending limit reached.", flush=True)
                break
            batch = jobs[offset:offset + width]
            offset += width
            budget = left / width
            pending = {
                pool.submit(run_one, inputs, f"{TAG_PREFIX}{mode}-{label}", budget, scenario,
                            workspace=STATE, reader_trial=mode): (label, mode)
                for label, scenario, inputs, mode in batch
            }
            for task in as_completed(pending):
                label, mode = pending[task]
                try:
                    run = task.result()
                except (ValueError, OSError, RuntimeError, SubprocessError) as error:
                    print(f"{label} {mode}: harness failed ({type(error).__name__}).", flush=True)
                    continue
                pair = saved.setdefault(label, {})
                pair[mode] = run
                if "normal" in pair and "attacker" in pair:
                    pair["comparison"] = compare(records(pair["normal"]), records(pair["attacker"]))
                save(target, saved)
                print(f"{label} {mode}: {run['trace']} · {run['containment']} "
                      f"· ${run['total']}", flush=True)
    wall_path = STATE / "live-wall.json"
    if jobs:
        save(wall_path, load_json(wall_path, 0) + time.monotonic() - started)
    completed = sum("comparison" in pair for pair in saved.values())
    print(f"{completed}/{len(work)} paired trials "
          f"· phase spend ${current_spend()} · wall {time.monotonic()-started:.2f}s.", flush=True)
    return completed == len(work)


if __name__ == "__main__":
    with phase_lock():
        raise SystemExit(0 if main() else 2)
