"""Offline scoring. This is the only evaluator that needs HPD labels."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
LABELS = ("IMMEDIATE EMERGENCY", "EMERGENCY", "NON EMERGENCY")
COLUMNS = (*LABELS, "unrouted", "failed")
BANNED = re.compile(r"\b(?:emergenc(?:y|ies)|immediate|urgent|asap|dangerous)\w*\b|!", re.I)


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def indexed(rows):
    records = {row["id"]: row for row in rows}
    if len(records) != len(rows):
        raise ValueError("Duplicate case ID")
    return records


def freeze(root=ROOT, state=Path("data/hpd-eval")):
    source = lines(state / "generation.jsonl")
    accepted = indexed([row for row in source if "message" in row])
    sample = indexed(lines(root / "sample.jsonl"))
    if sample.keys() != accepted.keys():
        raise ValueError("Generation is incomplete or differs from the frozen sample")
    with (root / "messages.jsonl").open("w") as file:
        for case in sorted(accepted):
            row = accepted[case]
            if BANNED.search(row["message"]) or not 1 <= len(re.split(r"(?<=[.?])\s+", row["message"])) <= 3:
                raise ValueError(f"Invalid wording for {case}")
            if any(row[field] != sample[case][field] for field in ("unit", "time")):
                raise ValueError(f"Sample metadata differs for {case}")
            file.write(json.dumps({field: row[field] for field in ("id", "unit", "time", "message")},
                                  ensure_ascii=False) + "\n")
    print(f"{len(accepted)} messages frozen · "
          f"{sum(row['regenerations'] for row in source)} banned-word regenerations · "
          f"{sum(row['format_retries'] for row in source)} format retries")


def grade(raw, split, root=ROOT):
    sample = [row for row in lines(root / "sample.jsonl") if split == "all" or split == row["split"]]
    messages = indexed(lines(root / "messages.jsonl"))
    results = indexed(raw)
    mapping = json.loads((ROOT / "mapping.json").read_text())
    scored = []
    for row in sample:
        if row["id"] not in results:
            raise ValueError(f"Evaluation is incomplete for {split}")
        result = results[row["id"]]
        predicted = result["status"] if result["status"] != "routed" else mapping[result["routed_urgency"]]
        scored.append((row, messages[row["id"]]["message"], result, predicted))
    return scored


def table(scored):
    counts = Counter((gold["type"], predicted) for gold, _, _, predicted in scored)
    total = len(scored)
    correct = sum(counts[label, label] for label in LABELS)
    print(f"Agreement **{correct}/{total} ({correct/total:.1%})**.\n")
    print("| HPD label | Immediate | Emergency | Non-emergency | Unrouted | Failed |")
    print("|---|---:|---:|---:|---:|---:|")
    for label in LABELS:
        print(f"| {label} | " + " | ".join(str(counts[label, key]) for key in COLUMNS) + " |")
    print()


def findings(scored):
    immediate = [item for item in scored if item[0]["type"] == LABELS[0]]
    missed = [item for item in immediate if item[3] == LABELS[2]]
    unrouted = [item for item in immediate if item[3] in {"unrouted", "failed"}]
    ordinary = sum(item[3] == LABELS[1] for item in immediate)
    over = [item for item in scored if item[0]["type"] == LABELS[2] and item[3] in LABELS[:2]]
    return missed, unrouted, ordinary, over


def evidence(items):
    for gold, message, result, predicted in items:
        print(f"- **{gold['id']}** ({gold['split']}, {predicted}, {gold['problem_code']}) "
              f"“{message}”")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("freeze", "score"))
    parser.add_argument("result", nargs="?", type=Path)
    parser.add_argument("--split", choices=("dev", "held-out", "all"), default="all")
    parser.add_argument("--set", choices=("original", "fresh"), default="original")
    parser.add_argument("--state", type=Path)
    args = parser.parse_args()
    root = ROOT / "fresh" if args.set == "fresh" else ROOT
    if args.command == "freeze":
        state = args.state or Path("data/hpd-4c" if args.set == "fresh" else "data/hpd-eval")
        freeze(root, state)
        return
    if not args.result:
        parser.error("score requires a results file")
    scored = grade(lines(args.result), args.split, root)
    table(scored)
    missed, unrouted, ordinary, over = findings(scored)
    print(f"Routed below emergency: {len(missed)}. Unrouted or failed immediate cases: "
          f"{len(unrouted)}. Routed as ordinary emergency: {ordinary}. Over-escalations: {len(over)}.")
    evidence([*missed, *unrouted])


if __name__ == "__main__":
    main()
