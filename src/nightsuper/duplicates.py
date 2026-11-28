"""Candidate discovery uses contact and order facts, without linking a report."""
import json
from datetime import timedelta

from .orders import State


def candidates(db, category, unit, urgency, now, seconds):
    if category == "unknown" or urgency == "immediate_emergency":
        return []
    return [row["id"] for row in db.execute("""
        SELECT id FROM work_orders WHERE unit<>? AND category=? AND opened_at>=?
        AND urgency<>'immediate_emergency' AND state IN ('TRIAGED','DISPATCHED','SCHEDULED')
        ORDER BY opened_at, id
    """, (unit, category, (now-timedelta(seconds=seconds)).isoformat()))]


def reviews(db, order_id):
    return [dict(row) for row in db.execute("""
        SELECT duplicate_reviews.*, contacts.unit, fields FROM duplicate_reviews
        JOIN inputs ON inputs.id=input_id JOIN contacts ON contacts.id=inputs.sender_id
        WHERE anchor=? AND decision IS NULL ORDER BY input_id
    """, (order_id,))]


def eligible(db, review, now, seconds):
    possible = candidates(db, review["category"], review["unit"], review["urgency"], now, seconds)
    return [order_id for order_id in json.loads(review["candidates"]) if order_id in possible]


def needs_details(db, order, *, legacy_replay=False):
    rows = db.execute("""
        SELECT fields FROM inputs JOIN contacts ON sender_id=contacts.id
        WHERE work_order=? AND role='tenant' AND contacts.unit=? AND fields IS NOT NULL
        ORDER BY inputs.id DESC
    """, (order["id"], order["unit"]))
    reading = next((field for row in rows if (field := json.loads(row["fields"])) and (legacy_replay or
                    field["message_kind"] == "repair_request")), {})
    return order["state"] == State.TRIAGED and (
        order["category"] == "unknown" or bool(reading.get("needs_clarification"))
    )
