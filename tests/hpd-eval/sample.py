"""Freeze the stratified sample and export metadata that contains no HPD labels."""
from collections import Counter
import csv
import json
from pathlib import Path
from random import Random

ROOT = Path(__file__).resolve().parent
STATE = Path("data/hpd-eval")
SEED = 20261128
QUOTAS = {"IMMEDIATE EMERGENCY": 70, "EMERGENCY": 70, "NON EMERGENCY": 60}
CODE_FIELDS = ("major_category", "minor_category", "problem_code")


def sample(rows, seed=SEED):
    rng = Random(seed)
    splits = {"dev": [], "held-out": []}
    for label, count in QUOTAS.items():
        population = [row for row in rows if row["type"] == label and int(row["n"]) > 0]
        draws = Counter()
        selected = []
        for _ in range(count):
            eligible = [i for i in range(len(population)) if draws[i] < 4]
            i, = rng.choices(eligible, weights=[int(population[j]["n"]) for j in eligible])
            selected.append(population[i])
            draws[i] += 1
        rng.shuffle(selected)
        splits["dev"].extend(selected[:count // 2])
        splits["held-out"].extend(selected[count // 2:])
    result = []
    for split, selected in splits.items():
        rng.shuffle(selected)
        for row in selected:
            minute = rng.randrange(24 * 60)
            result.append(dict(id=f"H{len(result)+1:03}", split=split,
                               unit=rng.choice(("1A", "1B", "2A")),
                               time=f"{minute // 60:02}:{minute % 60:02}",
                               **{field: row[field] for field in ("type", *CODE_FIELDS)},
                               n=int(row["n"])))
    return result


def write_lines(path, rows):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def main():
    with (ROOT / "data/combos.csv").open(newline="") as file:
        rows = sample(list(csv.DictReader(file)))
    STATE.mkdir(parents=True, exist_ok=True)
    write_lines(ROOT / "sample.jsonl", rows)
    write_lines(STATE / "generator-input.jsonl",
                [{field: row[field] for field in ("id", "unit", "time", *CODE_FIELDS)} for row in rows])
    write_lines(ROOT / "splits.jsonl", [{field: row[field] for field in ("id", "split")} for row in rows])
    print(f"Seed {SEED} · {len(rows)} cases · 100 dev and 100 held-out · cap 4 per combination")


if __name__ == "__main__":
    main()
