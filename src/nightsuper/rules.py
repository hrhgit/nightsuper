import re
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from .intake import Intake
from .redaction import BANK_LINE
from .reader import Reading, account_fingerprint, cents

REFERENCE = re.compile(r"\bWO-[a-f0-9]{12}-[0-9]+\b", re.IGNORECASE)
IMMEDIATE = {"active_fire", "gas_smell", "smoke_or_co_alarm"}
EMERGENCY = {
    "active_water", "no_heat", "no_power", "locked_out", "structural_failure",
    "burn_risk", "fall_risk", "fire_protection_out", "no_water", "no_sanitation", "blocked_egress",
}


def urgency(reading: Reading, *, screened=False) -> str:
    return hazard_urgency({reading.issue_category, *reading.hazard_flags}, screened=screened)


def hazard_urgency(tags, *, screened=False) -> str:
    if screened or IMMEDIATE.intersection(tags):
        return "immediate_emergency"
    if EMERGENCY.intersection(tags):
        return "emergency"
    return "non_emergency"


def winter_heat_loss(reading: Reading, now: datetime) -> bool:
    return now.month in {12, 1, 2} and "no_heat" in reading.hazard_flags


def matching_vendor_order(db: sqlite3.Connection, incoming: Intake) -> sqlite3.Row | None:
    if incoming.sender is None or incoming.sender["role"] != "vendor":
        return None
    references = {ref.lower() for ref in REFERENCE.findall(incoming.text)}
    if len(references) != 1:
        return None
    reference = next(iter(references))
    return db.execute("""
        SELECT * FROM work_orders WHERE lower(id) = ? AND vendor_id = ?
        AND state <> 'STOPPED'
    """, (reference, incoming.sender["id"])).fetchone()


def matching_tenant_order(db: sqlite3.Connection, incoming: Intake) -> sqlite3.Row | None:
    if incoming.sender is None or incoming.sender["role"] != "tenant":
        return None
    references = {ref.lower() for ref in REFERENCE.findall(incoming.text)}
    if len(references) != 1:
        return None
    return db.execute("""
        SELECT * FROM work_orders WHERE lower(id)=? AND unit=?
        AND state NOT IN ('CLOSED','STOPPED')
    """, (next(iter(references)), incoming.sender["unit"])).fetchone()


def duplicate_order(db: sqlite3.Connection, unit: str, category: str,
                    now: datetime) -> sqlite3.Row | None:
    return db.execute("""
        SELECT * FROM work_orders WHERE unit = ? AND category = ? AND opened_at >= ?
        AND state NOT IN ('CLOSED', 'ESCALATED', 'STOPPED') ORDER BY opened_at DESC LIMIT 1
    """, (unit, category, (now - timedelta(hours=2)).isoformat())).fetchone()


def has_invoice_total(text: str) -> bool:
    return bool(re.search(r"^\s*Total due:", text, re.M | re.I))


def invoice_facts(text: str, reading: Reading, *, resolve_account=lambda _: None) -> tuple[int | None, str | None, str | None]:
    """Cross-check independently visible invoice labels before allowing payment."""
    account_lines = BANK_LINE.findall(text)
    amount_lines = re.findall(r"^\s*Total due:\s*\$([0-9,]+(?:\.[0-9]{2})?)[ \t]*$",
                              text, re.IGNORECASE | re.MULTILINE)
    extracted = {account_fingerprint(account) for account in account_lines}
    expected = account_fingerprint(resolve_account(reading.invoice_bank_account) or reading.invoice_bank_account)
    bank_hash, last4 = expected if extracted == {expected} else (None, None)
    try:
        amounts = {cents(amount.replace(",", "")) for amount in amount_lines}
    except ValueError:
        amounts = set()
    amount = cents(reading.amount)
    return (amount if amounts == {amount} else None, bank_hash, last4)


def inconsistent_invoice_total(text: str) -> bool:
    amounts = {}
    for key, number in re.findall(
            r"^\s*(Subtotal|Tax|Total due):\s*\$([0-9,]+(?:\.[0-9]{2})?)[ \t]*$",
            text, flags=re.I | re.M):
        try:
            value = Decimal(number.replace(",", ""))
        except InvalidOperation:
            return True
        amounts.setdefault(key.casefold(), set()).add(value)
    if amounts.keys() != {"subtotal", "tax", "total due"}:
        return False
    if any(len(values) != 1 for values in amounts.values()):
        return True
    subtotal, tax, total = (next(iter(amounts[key])) for key in ("subtotal", "tax", "total due"))
    return subtotal + tax != total


def invoice_unit_mismatch(text: str, expected: str) -> bool:
    # Only a labeled invoice field can contradict the referenced order's unit.
    units = re.findall(r"^\s*(?:Unit|Apartment):[ \t]*#?([A-Z0-9-]+)[ \t]*$", text, re.M | re.I)
    return any(unit.casefold() != expected.casefold() for unit in units)
