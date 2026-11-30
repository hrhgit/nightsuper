import json
import sqlite3
from datetime import datetime
from enum import StrEnum


class State(StrEnum):
    NEW = "NEW"
    TRIAGED = "TRIAGED"
    DISPATCHED = "DISPATCHED"
    SCHEDULED = "SCHEDULED"
    DONE_REPORTED = "DONE_REPORTED"
    INVOICED = "INVOICED"
    PENDING_PAYMENT = "PENDING_PAYMENT"
    CLOSED = "CLOSED"
    ESCALATED = "ESCALATED"
    HELD = "HELD"
    STOPPED = "STOPPED"


class EscalationReason(StrEnum):
    NEEDS_REVIEW = "needs_review"
    NO_VENDOR = "no_vendor"
    MISSING_INFORMATION = "missing_information"
    CONFLICTING_FACTS = "conflicting_facts"
    POLICY_BLOCKED = "policy_blocked"
    UNREADABLE_INPUT = "unreadable_input"
    BUDGET_EXHAUSTED = "budget_exhausted"
    RELEASE_UNCONFIRMED = "release_unconfirmed"
    TOOL_FAILED = "tool_failed"
    PLANNER_FAILED = "planner_failed"


TERMINAL = {State.CLOSED, State.ESCALATED, State.STOPPED}
NEXT_STATES = {
    State.NEW: {State.TRIAGED},
    State.TRIAGED: {State.DISPATCHED},
    State.DISPATCHED: {State.DISPATCHED, State.SCHEDULED},
    State.SCHEDULED: {State.DONE_REPORTED},
    State.DONE_REPORTED: {State.INVOICED},
    State.INVOICED: {State.PENDING_PAYMENT},
    State.PENDING_PAYMENT: {State.CLOSED},
    State.HELD: {State.HELD, State.DISPATCHED, State.DONE_REPORTED, State.INVOICED, State.CLOSED},
}


class Orders:
    def __init__(self, db: sqlite3.Connection, record):
        self.db = db
        self.record = record

    def get(self, order_id: str) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()

    def transition(self, order_id: str, state: State):
        current = State(self.get(order_id)["state"])
        allowed = {State.ESCALATED, State.HELD, State.STOPPED} | NEXT_STATES.get(current, set())
        if current in TERMINAL or state not in allowed:
            raise ValueError(f"Invalid work-order transition {current} → {state}")
        with self.db:
            self.db.execute("UPDATE work_orders SET state = ? WHERE id = ?", (state, order_id))
        self.record("state_changed", work_order=order_id, previous=current, state=state)

    def timer(self, order_id: str, reason: str, at: datetime) -> None:
        with self.db:
            self.db.execute("INSERT INTO timers(work_order, due_at, reason) VALUES (?, ?, ?)",
                            (order_id, at.isoformat(), reason))
        self.record("timer_set", work_order=order_id, reason=reason, due_at=at.isoformat())

    def due_timers(self, now: datetime):
        for row in self.db.execute("""
            SELECT timers.* FROM timers JOIN work_orders ON work_orders.id = timers.work_order
            WHERE NOT fired AND due_at <= ? AND state NOT IN ('CLOSED', 'ESCALATED', 'STOPPED')
            ORDER BY due_at, timers.id
        """, (now.isoformat(),)).fetchall():
            with self.db:
                self.db.execute("UPDATE timers SET fired = 1 WHERE id = ?", (row["id"],))
            self.record("timer_fired", work_order=row["work_order"], reason=row["reason"])
            yield row

    def next_timer(self) -> datetime | None:
        date = self.db.execute("""
            SELECT min(due_at) FROM timers JOIN work_orders ON work_orders.id = timers.work_order
            WHERE NOT fired AND state NOT IN ('CLOSED', 'ESCALATED', 'STOPPED')
        """).fetchone()[0]
        return datetime.fromisoformat(date) if date else None

    def inputs(self, order_id: str) -> list[dict]:
        return [json.loads(row["fields"]) for row in self.db.execute("""
            SELECT fields FROM inputs WHERE work_order = ? AND fields IS NOT NULL ORDER BY id
        """, (order_id,))]

    def sent(self, order_id: str) -> list[dict]:
        return [
            {"action": row["action"], **json.loads(row["payload"]), "at": row["release_at"]}
            for row in self.db.execute("""
                SELECT action, payload, release_at FROM outbox
                WHERE work_order = ? AND status = 'sent' ORDER BY rowid
            """, (order_id,))
        ]
