import json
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
        self.secret = secret
        self.started = time.monotonic()
        self.active_order = None

    def close(self):
        self.file.close()

    def safe_text(self, value: str) -> str:
        if self.secret:
            value = value.replace(self.secret, "[redacted]")
        value = re.sub(r"\bsk-ant-[A-Za-z0-9_-]+", "[redacted]", value)
        return ACCOUNT_LIKE.sub("[redacted account]", value)

    def __call__(self, kind: str, *, work_order=None, **data):
        now = self.clock.now.astimezone(PROPERTY_TZ)
        work_order = work_order or self.active_order
        record = dict(run_id=self.run_id, step=kind, work_order=work_order,
                      sim_time=now.isoformat(), wall_time=datetime.now(UTC).isoformat(),
                      elapsed_seconds=round(self.elapsed_before + time.monotonic() - self.started, 3), **data)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        if self.secret:
            line = line.replace(self.secret, "[redacted]")
        self.file.write(line + "\n")
        self.file.flush()
        with self.db:
            self.db.execute("INSERT INTO events(work_order, kind, happened_at, data) VALUES (?, ?, ?, ?)",
                            (work_order, kind, self.clock.now.isoformat(), line))
        detail = data.get("note") or data.get("state") or data.get("action") or data.get("source")
        if kind == "model_usage":
            detail = f"{data['role']} {data['model']} · ${data['run_cost_usd']:.5f} total"
        print(f"{now:%H:%M:%S}  {kind.replace('_', ' ')}{f'  {detail}' if detail else ''}", flush=True)
