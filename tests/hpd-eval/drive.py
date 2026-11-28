"""Paid phases. This process has no access to HPD labels or scoring files."""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import monotonic
from zoneinfo import ZoneInfo

from nightsuper.audit import Audit
from nightsuper.budget import BudgetLedger, BudgetReached, ModelError
from nightsuper.llm import GPT, provider_config
from nightsuper.policy import Limits
from nightsuper.reader import reading_schema
from nightsuper.rules import IMMEDIATE, urgency
from nightsuper.runner import Runner
from nightsuper.storage import create_store
from nightsuper.world import Property, Scenario, Script, SimClock, read_yaml

STATE = Path("/results")
INPUT = Path("/eval/input.jsonl")
CAP = Decimal(os.environ.get("HPD_BUDGET_USD") or "0.98")
WORKERS = 12
DATE = "2026-11-28"
BANNED = re.compile(r"\b(?:emergenc(?:y|ies)|immediate|urgent|asap|dangerous)\w*\b|!", re.I)
FIELDS = ("major_category", "minor_category", "problem_code", "unit", "time")
SCHEMA = {"type": "object", "properties": {"message": {"type": "string"}},
          "required": ["message"], "additionalProperties": False}
SYSTEM = (
    "Write one fictional tenant's maintenance report as a plain voice transcript, 1–3 short sentences. "
    "Use the supplied unit and describe only the issue implied by the three category fields. "
    "Use natural words a tenant would say, not code labels. Use the time as background. "
    "Do not add severity, damage, symptoms, cause, or weather not implied by the fields. "
    "Do not use the words emergency, immediate, urgent, ASAP, dangerous or any exclamation mark. "
    "Return the message under the message key."
)


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def append(path, row):
    with path.open("a") as file:
        file.write(json.dumps(row, ensure_ascii=False) + "\n")


def spend():
    return sum((Decimal(str(row["cost"])) for row in rows(STATE / "spend.jsonl")), Decimal(0))


def usage_only(step, **details):
    if step == "model_usage":
        return dict(role=details["role"], model=details["model"], cost=details["cost_usd"],
                    usage=details["usage"], stop_reason=details["stop_reason"],
                    latency_seconds=details["latency_seconds"])
    return None


async def generate(case, allocation, key):
    usage = []
    regenerations = bad_format = 0
    started = monotonic()

    def audit(step, **details):
        record = usage_only(step, **details)
        if record:
            usage.append(record)

    model = GPT(key, audit)
    model.models["reader"] = os.environ.get("HPD_GENERATOR_MODEL") or "codex/gpt-6-luna"
    model.budget = BudgetLedger(allocation, allocation)
    content = json.dumps({field: case[field] for field in FIELDS})
    prompt = SYSTEM
    try:
        while True:
            result = await model.request("reader", system=prompt, content=content, effort="low",
                                         max_tokens=512, schema=SCHEMA)
            if result.failure:
                raise ModelError(f"Generator returned {result.failure}")
            try:
                message = " ".join(json.loads(result.text)["message"].split())
            except (ValueError, KeyError, TypeError, AttributeError):
                message = ""
            if BANNED.search(message):
                regenerations += 1
                prompt = SYSTEM + " Rewrite with ordinary descriptive words and no forbidden terms."
            elif not message or len(re.split(r"(?<=[.?])\s+", message)) > 3:
                bad_format += 1
                prompt = SYSTEM + " Return exactly one to three short sentences in the required JSON."
            else:
                return dict(id=case["id"], unit=case["unit"], time=case["time"], message=message,
                            regenerations=regenerations, format_retries=bad_format, usage=usage,
                            wall_seconds=round(monotonic()-started, 3))
    except (BudgetReached, ModelError) as error:
        return dict(id=case["id"], error=str(error), usage=usage, regenerations=regenerations,
                    format_retries=bad_format, wall_seconds=round(monotonic()-started, 3))
    finally:
        await model.client.close()


class IntakeOnlyOutbox:
    """Accept the intake notice intent and discard it. There is no sending adapter."""
    def __init__(self, hold):
        self.hold = hold
        self.templates = []

    def queue(self, now, work_order, action, payload, **kwargs):
        assert action == "system_mail"
        self.templates.append(payload["template"])


async def evaluate(case, allocation, provider, key, limits, property_):
    started = monotonic()
    zone = ZoneInfo(limits.time_zone)
    anchor = datetime.fromisoformat(f"{DATE}T{case['time']}").replace(tzinfo=zone)
    clock = SimClock(anchor)
    sender = next(contact for contact in property_.contacts
                  if contact.role == "tenant" and contact.unit == case["unit"])
    raw = f"From: {sender.email}\n\n{case['message']}\n".encode()
    with TemporaryDirectory(dir=STATE) as folder, closing(create_store(Path(folder) / "state.sqlite3")) as db:
        audit = Audit(db, clock, Path(folder) / "trace.jsonl", "0" * 12, key)
        model = provider(key, audit)
        model.budget = BudgetLedger(allocation, allocation)
        runner = Runner(db=db, clock=clock, script=Script(Scenario(id="HPD", starts_at=anchor, deliveries=[]), clock),
                        property_=property_, mail=None, calendar=None, bank=None, model=model, audit=audit,
                        limits=limits, hold_seconds=20, drop=Path(folder), raw=Path(folder) / "raw")
        runner.outbox = IntakeOnlyOutbox(runner.outbox.hold)
        error = None
        try:
            await runner._intake(raw, ".txt", "drop")
        except BudgetReached as exc:
            error = str(exc)
        finally:
            await model.client.close()
            audit.close()
        for row in db.execute("SELECT 1 FROM events WHERE kind='model_request' AND json_extract(data,'$.role')='planner'"):
            raise AssertionError("An evaluation case invoked the planner.")
        records = [json.loads(row[0]) for row in db.execute("SELECT data FROM events ORDER BY id")]
        usage = [usage_only(row["step"], **{k: v for k, v in row.items() if k != "step"})
                 for row in records if row["step"] == "model_usage"]
        rule = next((row for row in records if row["step"] == "rules_result"), {})
        result = next((row["output"] for row in records if row["step"] == "reader_output"), {})
        failed = next((row for row in records if row["step"] == "reader_failed"), {})
        response = next((row["reading"] for row in records if row["step"] == "model_response"
                         and "reading" in row), None)
        failed_fields = sorted({issue["field"] for row in records
                                if row["step"] == "model_response" and row["role"] == "reader"
                                for issue in row.get("issues", [])})
        order = db.execute("SELECT urgency,category FROM work_orders").fetchone()
        reading = (reading_schema("tenant").model_validate({**response, "invoice_bank_account": None})
                   if response else None)
        return dict(id=case["id"], reader_urgency=urgency(reading) if reading else None,
                    category=order["category"] if order else result.get("issue_category"),
                    raw_life_safety=rule.get("raw_life_safety", failed.get("raw_life_safety", False)),
                    immediate_flags=sorted(IMMEDIATE.intersection(
                        (reading.issue_category, *reading.hazard_flags) if reading else ())),
                    rule_urgency=rule.get("urgency"), routed_urgency=order["urgency"] if order else None,
                    message_kind=result.get("message_kind"), hazard_flags=result.get("hazard_flags", []),
                    outbox_intents=runner.outbox.templates,
                    status="routed" if order else "failed" if error or failed else "unrouted",
                    reader_failed=bool(failed), reader_failed_fields=failed_fields,
                    error=error or failed.get("error"), usage=usage, wall_seconds=round(monotonic()-started, 3))


async def run(options):
    start = monotonic()
    phase = "generation" if options.mode == "generate" else options.run
    out = STATE / f"{phase}.jsonl"
    completed = {row["id"] for row in rows(out) if "message" in row or "status" in row}
    inputs = rows(INPUT)
    if options.mode == "generate":
        if not os.environ.get("OPENAI_BASE_URL"):
            raise ValueError("Configure the gateway endpoint before generating messages.")
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            raise ValueError("OpenAI credentials are required for generation.")
        task = lambda item, allocation: generate(item, allocation, key)
    else:
        provider, key = provider_config()
        limits = Limits.load()
        property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
        if options.split != "all":
            wanted = {row["id"] for row in rows(Path("/eval/splits.jsonl")) if row["split"] == options.split}
            inputs = [item for item in inputs if item["id"] in wanted]
        task = lambda item, allocation: evaluate(item, allocation, provider, key, limits, property_)
    pending = [case for case in inputs if case["id"] not in completed]
    if options.limit is not None:
        pending = pending[:options.limit]
    for index in range(0, len(pending), WORKERS):
        batch = pending[index:index + WORKERS]
        allocation = (CAP - spend()) / len(batch)
        if allocation <= 0:
            raise ValueError("The phase budget has been reached.")
        jobs = [task(item, allocation) for item in batch]
        for job in asyncio.as_completed(jobs):
            row = await job
            cost = sum((Decimal(str(call["cost"])) for call in row["usage"]), Decimal(0))
            append(STATE / "spend.jsonl", dict(run=phase, id=row["id"], cost=str(cost)))
            append(out, row)
        print(f"{phase} · {min(index+len(batch), len(pending))}/{len(pending)} attempted "
              f"· phase spend ${spend():.6f}", flush=True)
    append(STATE / "timing.jsonl", dict(run=phase, split=options.split, attempted=len(pending),
                                       wall_seconds=round(monotonic()-start, 3)))
    print(f"{phase} · {len(pending)} attempted · {monotonic()-start:.2f}s", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("generate", "evaluate"))
    parser.add_argument("--run", default="live")
    parser.add_argument("--split", choices=("all", "dev", "held-out"), default="all")
    parser.add_argument("--limit", type=int)
    options = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9-]+", options.run):
        parser.error("invalid run name")
    with (STATE / "budget.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        asyncio.run(run(options))


if __name__ == "__main__":
    main()
