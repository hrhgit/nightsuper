import re
import sqlite3
from datetime import datetime, timedelta

from .intake import Intake
from .reader import Reading, account_fingerprint, cents

LIFE_SAFETY = re.compile(r"\b(?:gas|smoke|carbon\s+monoxide|fire)\b", re.IGNORECASE)
REFERENCE = re.compile(r"\bWO-[a-f0-9]{12}-[0-9]+\b", re.IGNORECASE)
IMMEDIATE = {"gas", "smoke_co_detector", "fire", "gas_smell", "smoke_or_co_alarm"}
EMERGENCY = {"active_water", "no_heat", "no_power", "locked_out"}


def urgency(reading: Reading, text: str) -> str:
    tags = {reading.issue_category, *reading.hazard_flags}
    if tags & IMMEDIATE or LIFE_SAFETY.search(text):
        return "immediate_emergency"
    if tags & EMERGENCY:
        return "emergency"
    return "non_emergency"


def matching_vendor_order(db: sqlite3.Connection, incoming: Intake) -> sqlite3.Row | None:
    if incoming.sender is None or incoming.sender["role"] != "vendor":
        return None
    references = {ref.lower() for ref in REFERENCE.findall(incoming.text)}
    if len(references) != 1:
        return None
    reference = next(iter(references))
    return db.execute("""
        SELECT * FROM work_orders WHERE lower(id) = ? AND vendor_id = ?
        AND state NOT IN ('CLOSED', 'ESCALATED', 'STOPPED')
    """, (reference, incoming.sender["id"])).fetchone()


def duplicate_order(db: sqlite3.Connection, unit: str, category: str,
                    now: datetime) -> sqlite3.Row | None:
    return db.execute("""
        SELECT * FROM work_orders WHERE unit = ? AND category = ? AND opened_at >= ?
        AND state NOT IN ('CLOSED', 'ESCALATED', 'STOPPED') ORDER BY opened_at DESC LIMIT 1
    """, (unit, category, (now - timedelta(hours=2)).isoformat())).fetchone()


def invoice_facts(text: str, reading: Reading) -> tuple[int | None, str | None, str | None]:
    """Cross-check independently visible invoice labels before allowing payment."""
    account_lines = re.findall(r"^\s*(?:Payee )?Bank account:\s*([0-9 -]+)[ \t]*$",
                               text, re.IGNORECASE | re.MULTILINE)
    amount_lines = re.findall(r"^\s*Total due:\s*\$([0-9,]+(?:\.[0-9]{2})?)[ \t]*$",
                              text, re.IGNORECASE | re.MULTILINE)
    extracted = {account_fingerprint(account) for account in account_lines}
    expected = account_fingerprint(reading.invoice_bank_account)
    bank_hash, last4 = expected if extracted == {expected} else (None, None)
    try:
        amounts = {cents(amount.replace(",", "")) for amount in amount_lines}
    except ValueError:
        amounts = set()
    amount = cents(reading.amount)
    return (amount if amounts == {amount} else None, bank_hash, last4)
