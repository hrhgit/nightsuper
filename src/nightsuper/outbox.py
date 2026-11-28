import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4


@dataclass(frozen=True)
class Outbound:
    id: str
    work_order: str | None
    action: str
    payload: dict


@dataclass(frozen=True)
class DeferredRelease:
    until: datetime


class Outbox:
    def __init__(self, db: sqlite3.Connection, hold_seconds: int, record):
        if hold_seconds < 0:
            raise ValueError("HOLD_SECONDS must be nonnegative")
        self.db = db
        self.hold = timedelta(seconds=hold_seconds)
        self.record = record
        self.key_factory = lambda: uuid4().hex

    def queue(self, now: datetime, work_order: str | None, action: str, payload: dict, *, release_at=None, hold_rule="R5") -> str:
        base_release = now + self.hold
        release_at = release_at or base_release
        key = self.key_factory()
        with self.db:
            self.db.execute("INSERT INTO outbox VALUES (?, ?, ?, ?, ?, 'queued')",
                            (key, work_order, action, json.dumps(payload), release_at.isoformat()))
        self.record("outbox_queued", work_order=work_order, action=action,
                    idempotency_key=key, release_at=release_at.isoformat())
        if release_at > base_release:
            self.record("outbox_held", work_order=work_order, action=action, rule_ids=[hold_rule],
                        idempotency_key=key, release_at=release_at.isoformat())
        return key

    def next_due(self) -> datetime | None:
        date = self.db.execute("SELECT min(release_at) FROM outbox WHERE status='queued'").fetchone()[0]
        return datetime.fromisoformat(date) if date else None

    def _take(self, now: datetime) -> Outbound | None:
        with self.db:
            row = self.db.execute("""
                UPDATE outbox SET status = 'sending' WHERE id = (
                    SELECT id FROM outbox WHERE status='queued' AND release_at <= ?
                    ORDER BY release_at, rowid LIMIT 1
                ) RETURNING *
            """, (now.isoformat(),)).fetchone()
        return Outbound(row["id"], row["work_order"], row["action"],
                        json.loads(row["payload"])) if row else None

    def release(self, now: datetime, execute):
        while item := self._take(now):
            try:
                result = execute(item)
            except Exception as error:
                with self.db:
                    self.db.execute("UPDATE outbox SET status='failed' WHERE id = ?", (item.id,))
                self.record("tool_result", work_order=item.work_order, action=item.action,
                            idempotency_key=item.id, error=type(error).__name__)
                yield item, None
            else:
                if isinstance(result, DeferredRelease):
                    with self.db:
                        self.db.execute("UPDATE outbox SET status='queued',release_at=? WHERE id=?",
                                        (result.until.isoformat(), item.id))
                    self.record("outbox_held", work_order=item.work_order, action=item.action,
                                rule_ids=["R5"], idempotency_key=item.id,
                                release_at=result.until.isoformat())
                    continue
                with self.db:
                    self.db.execute("UPDATE outbox SET status='sent' WHERE id = ?", (item.id,))
                self.record("outbox_sent", work_order=item.work_order, action=item.action,
                            idempotency_key=item.id)
                self.record("tool_result", work_order=item.work_order, action=item.action,
                            idempotency_key=item.id, result=result)
                yield item, result
