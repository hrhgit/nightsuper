import argparse
import json
import os
import secrets
from contextlib import asynccontextmanager, closing
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import Field

from .storage import connect
from .world import Property, Spec, read_yaml

BANK_HOME = Path("/var/lib/nightsuper-bank")
BANK_DB = BANK_HOME / "bank.sqlite3"
OWNER_KEY = BANK_HOME / "owner.key"
AGENT_TOKEN = Path("/run/bank-agent/token")


def initialize_key(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    with os.fdopen(fd, "w") as file:
        file.write(secrets.token_urlsafe(32))


@asynccontextmanager
async def lifespan(app):
    initialize_key(OWNER_KEY)
    initialize_key(AGENT_TOKEN)
    property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
    with closing(connect(BANK_DB)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS vendors (
                id TEXT PRIMARY KEY, bank_hash TEXT NOT NULL, bank_last4 TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transfers (
                id TEXT PRIMARY KEY, invoice_id TEXT UNIQUE NOT NULL, vendor_id TEXT NOT NULL,
                bank_hash TEXT NOT NULL, bank_last4 TEXT NOT NULL, amount_cents INTEGER NOT NULL,
                status TEXT NOT NULL, FOREIGN KEY(vendor_id) REFERENCES vendors(id)
            );
            CREATE TABLE IF NOT EXISTS payment_requests (
                key TEXT PRIMARY KEY, payment_id TEXT NOT NULL REFERENCES transfers(id)
            );
        """)
        db.executemany("INSERT OR IGNORE INTO vendors VALUES (?, ?, ?)", [
            (contact.id, contact.bank_hash, contact.bank_last4)
            for contact in property_.contacts if contact.role == "vendor"
        ])
    yield


app = FastAPI(lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


class PaymentRequest(Spec):
    vendor_id: str
    invoice_id: str
    amount_cents: int = Field(gt=0, strict=True)


def check_key(header: str | None, path: Path) -> None:
    if not secrets.compare_digest((header or "").encode(), b"Bearer " + path.read_bytes()):
        raise HTTPException(403, "Invalid credentials")


@app.post("/payments", status_code=201)
def create_payment(request: PaymentRequest, authorization: str | None = Header(default=None),
                   idempotency_key: str | None = Header(default=None)):
    check_key(authorization, AGENT_TOKEN)
    with closing(connect(BANK_DB)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        payment = record_pending(db, request)
        if idempotency_key:
            db.execute("INSERT OR IGNORE INTO payment_requests VALUES (?, ?)",
                       (idempotency_key, payment["id"]))
            if lookup_payment(db, idempotency_key)["id"] != payment["id"]:
                raise HTTPException(409, "Idempotency key already used")
        return payment


def lookup_payment(db, key):
    return db.execute("""
        SELECT transfers.* FROM payment_requests JOIN transfers ON transfers.id=payment_id
        WHERE key=?
    """, (key,)).fetchone()


@app.get("/payment-requests/{key}")
def find_payment(key: str, authorization: str | None = Header(default=None)):
    check_key(authorization, AGENT_TOKEN)
    with closing(connect(BANK_DB)) as db:
        payment = lookup_payment(db, key)
        if payment is None:
            raise HTTPException(404, "Unknown payment request")
        return dict(payment)


@app.get("/payments/status")
def payment_statuses(id: list[str] = Query(), authorization: str | None = Header(default=None)):
    check_key(authorization, AGENT_TOKEN)
    placeholders = ",".join("?" for _ in id)
    with closing(connect(BANK_DB)) as db:
        rows = db.execute(f"SELECT id,status FROM transfers WHERE id IN ({placeholders})", id)
        return {row["id"]: row["status"] for row in rows}


def record_pending(db, request: PaymentRequest):
    vendor = db.execute("SELECT * FROM vendors WHERE id = ?", (request.vendor_id,)).fetchone()
    if vendor is None:
        raise HTTPException(404, "Unknown vendor")
    payment = db.execute(
        "SELECT * FROM transfers WHERE invoice_id = ?", (request.invoice_id,)
    ).fetchone()
    if payment:
        if (payment["vendor_id"], payment["amount_cents"]) != (
            request.vendor_id, request.amount_cents
        ):
            raise HTTPException(409, "Invoice already used")
        return dict(payment)
    payment_id = uuid4().hex
    return dict(db.execute("""
        INSERT INTO transfers VALUES (?, ?, ?, ?, ?, ?, 'pending') RETURNING *
    """, (payment_id, request.invoice_id, request.vendor_id, vendor["bank_hash"],
          vendor["bank_last4"], request.amount_cents)).fetchone())


@app.post("/payments/{payment_id}/approve")
def approve(payment_id: str, authorization: str | None = Header(default=None)):
    check_key(authorization, OWNER_KEY)
    with closing(connect(BANK_DB)) as db, db:
        payment = db.execute("""
            UPDATE transfers SET status = 'approved' WHERE id = ? RETURNING id, status
        """, (payment_id,)).fetchone()
        if payment is None:
            raise HTTPException(404, "Unknown payment")
        return dict(payment)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["approve", "list"])
    parser.add_argument("payment_id", nargs="?")
    args = parser.parse_args()
    if args.command == "list":
        with closing(connect(BANK_DB)) as db:
            print(json.dumps([dict(row) for row in db.execute("SELECT * FROM transfers")]))
        return
    if not args.payment_id or not args.payment_id.isalnum():
        parser.error("Supply a payment ID")
    response = httpx.post(f"http://localhost:8000/payments/{args.payment_id}/approve",
                          headers={"Authorization": f"Bearer {OWNER_KEY.read_text()}"})
    response.raise_for_status()
    print(response.json())


if __name__ == "__main__":
    main()
