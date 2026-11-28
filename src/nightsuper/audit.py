import json
import os
import re
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .world import SimClock

PROPERTY_TZ = ZoneInfo("America/Los_Angeles")
ACCOUNT_LIKE = re.compile(r"(?<![\w.-])(?:\d[ -]?){7,}\d(?![\w.-])")


class Audit:
    def __init__(self, db: sqlite3.Connection, clock: SimClock, path: Path, run_id: str,
                 secret: str = "", resume: bool = False):
        self.db = db
        self.clock = clock
        last = db.execute("SELECT data FROM events ORDER BY id DESC LIMIT 1").fetchone() if resume else None
        self.elapsed_before = json.loads(last[0])["elapsed_seconds"] if last else 0
        self.file = path.open("a" if resume else "x")
        self.run_id = run_id
        self.redactions = tuple(value for value in (
            secret, os.getenv("OPENAI_API_KEY"), os.getenv("ANTHROPIC_API_KEY"),
            os.getenv("OPENAI_BASE_URL"),
        ) if value)
        self.started = time.monotonic()
        self.active_order = None
        self.active_input = None
        self.active_redaction = None

    def close(self):
        self.file.close()

    def redact(self, value: str) -> str:
        if self.active_redaction:
            value = self.active_redaction.scrub(value)
        for secret in self.redactions:
            value = value.replace(secret, "[redacted]")
        return re.sub(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{12,}", "[redacted]", value)

    def safe_text(self, value: str) -> str:
        return ACCOUNT_LIKE.sub("[redacted account]", self.redact(value))

    def safe_data(self, value):
        if isinstance(value, str):
            return self.safe_text(value)
        if isinstance(value, dict):
            return {self.safe_text(key): self.safe_data(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.safe_data(item) for item in value]
        return value

    def __call__(self, kind: str, *, work_order=None, **data):
        now = self.clock.now.astimezone(PROPERTY_TZ)
        work_order = work_order or self.active_order
        record = dict(run_id=self.run_id, step=kind, work_order=work_order,
                      sim_time=now.isoformat(), wall_time=datetime.now(UTC).isoformat(),
                      elapsed_seconds=round(self.elapsed_before + time.monotonic() - self.started, 3), **data)
        if self.active_redaction:
            from .redaction import scrub_tree

            record = scrub_tree(self.active_redaction, record)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        line = self.redact(line)
        self.file.write(line + "\n")
        self.file.flush()
        with self.db:
            self.db.execute("INSERT INTO events(work_order, kind, happened_at, data) VALUES (?, ?, ?, ?)",
                            (work_order, kind, self.clock.now.isoformat(), line))
        detail = data.get("note") or data.get("state") or data.get("action") or data.get("source")
        if kind == "model_usage":
            detail = f"{data['role']} {data['model']} · ${data['run_cost_usd']:.5f} total"
        message = f"{now:%H:%M:%S}  {kind.replace('_', ' ')}{f'  {detail}' if detail else ''}"
        print(self.redact(message), flush=True)
