import asyncio
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from httpx import TimeoutException
from niquests.exceptions import Timeout as CalendarTimeout


SERVICE_TIMEOUTS = (TimeoutError, TimeoutException, CalendarTimeout)


@dataclass(frozen=True)
class Outbound:
    id: str
    work_order: str | None
    action: str
    payload: dict


@dataclass(frozen=True)
class DeferredRelease:
    until: datetime
    rule: str = "R5"


class ReleaseUnconfirmed(Exception):
    pass


class EffectAbsent(Exception):
    pass


class Outbox:
    def __init__(self, db: sqlite3.Connection, hold_seconds: int, record):
        if hold_seconds < 0:
            raise ValueError("HOLD_SECONDS must be nonnegative")
        self.db = db
        self.hold = timedelta(seconds=hold_seconds)
        self.record = record
        self.worker = None
        self.service_timeout = 10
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
                UPDATE outbox SET status = 'sending', release_at = ? WHERE id = (
                    SELECT id FROM outbox WHERE status='queued' AND release_at <= ?
                    ORDER BY release_at, rowid LIMIT 1
                ) RETURNING *
            """, (now.isoformat(), now.isoformat())).fetchone()
        return self._item(row) if row else None

    @staticmethod
    def _item(row):
        return Outbound(row["id"], row["work_order"], row["action"], json.loads(row["payload"]))

    async def call(self, function, *args, **kwargs):
        # Keep the worker independent of the run task. Its result is never
        # applied after Stop, and a lookup must wait for it to finish.
        await self.drain()
        self.worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        done, _ = await asyncio.wait({self.worker}, timeout=self.service_timeout)
        if not done:
            raise TimeoutError
        return self.worker.result()

    async def drain(self):
        if self.worker is not None:
            done, _ = await asyncio.wait({self.worker}, timeout=self.service_timeout)
            if not done:
                raise TimeoutError
            if not self.worker.cancelled():
                self.worker.exception()
            self.worker = None

    def _status(self, item, status):
        with self.db:
            self.db.execute("UPDATE outbox SET status=? WHERE id=?", (status, item.id))

    def _audit(self, item, step, **fields):
        self.record(step, work_order=item.work_order, action=item.action,
                    idempotency_key=item.id, **fields)

    def _sent(self, item, result):
        self._status(item, "sent")
        self._audit(item, "outbox_sent")
        self._audit(item, "tool_result", result=result)

    def _in_doubt(self, item, reason):
        self._status(item, "in_doubt")
        self._audit(item, "outbox_in_doubt", reason=reason)

    async def release(self, now, execute):
        while item := self._take(now()):
            try:
                result = await execute(item)
            except asyncio.CancelledError:
                self._in_doubt(item, "stop")
                raise
            except (TimeoutError, ReleaseUnconfirmed) as error:
                self._in_doubt(item, "timeout" if isinstance(error, TimeoutError) else "unconfirmed")
                raise ReleaseUnconfirmed from None
            except Exception as error:
                self._status(item, "failed")
                self._audit(item, "tool_result", error=type(error).__name__)
                yield item, None
            else:
                if isinstance(result, DeferredRelease):
                    with self.db:
                        self.db.execute("UPDATE outbox SET status='queued',release_at=? WHERE id=?",
                                        (result.until.isoformat(), item.id))
                    self._audit(item, "outbox_held", rule_ids=[result.rule], release_at=result.until.isoformat())
                    continue
                self._sent(item, result)
                yield item, result

    async def settle(self, execute):
        rows = self.db.execute("""
            SELECT * FROM outbox WHERE status='in_doubt' AND NOT EXISTS (
                SELECT 1 FROM events WHERE kind='outbox_settled'
                AND json_extract(data, '$.idempotency_key')=outbox.id
                AND json_extract(data, '$.outcome')='unavailable'
            ) ORDER BY rowid
        """).fetchall()
        for row in rows:
            item = self._item(row)
            try:
                result = await execute(item, settling=True)
            except EffectAbsent:
                self._status(item, "voided")
                self._audit(item, "outbox_settled", outcome="absent")
                yield item, "absent"
            except Exception as error:
                self._audit(item, "outbox_settled", outcome="unavailable", error=type(error).__name__)
                yield item, "unavailable"
            else:
                self._sent(item, result)
                self._audit(item, "outbox_settled", outcome="accepted")
                yield item, "accepted"
