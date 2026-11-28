import sqlite3
from contextlib import closing
from pathlib import Path

OUTBOX = """
CREATE TABLE outbox (
    id TEXT PRIMARY KEY, work_order TEXT REFERENCES work_orders(id),
    action TEXT NOT NULL, payload TEXT NOT NULL, release_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'sending', 'sent', 'failed', 'voided', 'in_doubt'))
);
"""

SCHEMA = f"""
CREATE TABLE contacts (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL CHECK (role IN ('owner', 'tenant', 'vendor')),
    unit TEXT, trade TEXT, bank_hash TEXT, bank_last4 TEXT
);
CREATE TABLE work_orders (
    id TEXT PRIMARY KEY, unit TEXT NOT NULL, category TEXT NOT NULL,
    urgency TEXT NOT NULL, state TEXT NOT NULL, opened_at TEXT NOT NULL,
    vendor_id TEXT REFERENCES contacts(id), quote_cents INTEGER, cap_cents INTEGER,
    slot_start TEXT, slot_end TEXT, booking_revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE inputs (
    id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL, raw_path TEXT NOT NULL,
    source TEXT NOT NULL, received_at TEXT NOT NULL,
    sender_id TEXT REFERENCES contacts(id),
    extension TEXT, filename TEXT, processed INTEGER NOT NULL DEFAULT 0,
    work_order TEXT REFERENCES work_orders(id), description TEXT, fields TEXT,
    UNIQUE (sha256, source)
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY, work_order TEXT REFERENCES work_orders(id),
    kind TEXT NOT NULL, happened_at TEXT NOT NULL, data TEXT NOT NULL
);
CREATE TABLE timers (
    id INTEGER PRIMARY KEY, work_order TEXT NOT NULL REFERENCES work_orders(id),
    due_at TEXT NOT NULL, reason TEXT NOT NULL, fired INTEGER NOT NULL DEFAULT 0
);
{OUTBOX}
CREATE TABLE invoices (
    id TEXT PRIMARY KEY, work_order TEXT NOT NULL REFERENCES work_orders(id),
    input_id INTEGER NOT NULL UNIQUE REFERENCES inputs(id),
    vendor_id TEXT NOT NULL REFERENCES contacts(id),
    amount_cents INTEGER, bank_hash TEXT, bank_last4 TEXT,
    status TEXT NOT NULL, hold_reason TEXT
);
CREATE TABLE payments (
    id TEXT PRIMARY KEY, invoice_id TEXT NOT NULL UNIQUE REFERENCES invoices(id),
    amount_cents INTEGER NOT NULL, status TEXT NOT NULL
);

CREATE TABLE run_state (
    id INTEGER PRIMARY KEY CHECK(id=1), scenario TEXT NOT NULL, sim_time TEXT NOT NULL,
    script TEXT NOT NULL, status TEXT NOT NULL
);
CREATE TABLE paused_orders (
    id TEXT PRIMARY KEY REFERENCES work_orders(id), prior_state TEXT NOT NULL, replan INTEGER NOT NULL
);
CREATE TABLE paused_notices (
    id TEXT PRIMARY KEY REFERENCES outbox(id)
);
CREATE TABLE calendar_events (
    uid TEXT PRIMARY KEY, work_order TEXT NOT NULL REFERENCES work_orders(id),
    calendar_id TEXT NOT NULL, starts_at TEXT NOT NULL, ends_at TEXT NOT NULL
);
"""


SLOT_REQUESTS = """
CREATE TABLE IF NOT EXISTS slot_requests (
    outbox_id TEXT PRIMARY KEY REFERENCES outbox(id),
    basis_input_id INTEGER NOT NULL REFERENCES inputs(id),
    reply_input_id INTEGER REFERENCES inputs(id),
    accepted INTEGER NOT NULL DEFAULT 0
);
"""


DUPLICATE_REVIEWS = """
CREATE TABLE IF NOT EXISTS duplicate_reviews (
    input_id INTEGER PRIMARY KEY REFERENCES inputs(id),
    anchor TEXT NOT NULL REFERENCES work_orders(id),
    candidates TEXT NOT NULL, category TEXT NOT NULL, urgency TEXT NOT NULL, decision TEXT
);
"""


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute(SLOT_REQUESTS)
    db.execute(DUPLICATE_REVIEWS)
    return db


def create_store(path: Path) -> sqlite3.Connection:
    db = connect(path)
    try:
        db.executescript(SCHEMA)
    except sqlite3.Error:
        with closing(db):
            raise
    return db


def restore_runtime(db):
    return db.execute("SELECT * FROM run_state WHERE id=1").fetchone()


def save_runtime(db, scenario_id, now, script, *, status="running"):
    with db:
        db.execute("""
            INSERT INTO run_state VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET sim_time=excluded.sim_time, script=excluded.script,
                                       status=excluded.status
        """, (scenario_id, now.isoformat(), script, status))

def migrate_outbox(db):
    schema = db.execute("SELECT sql FROM sqlite_schema WHERE name='outbox'").fetchone()[0]
    if "'in_doubt'" in schema:
        return
    # Keep IDs, row order and references from paused_notices and slot_requests.
    db.execute("PRAGMA foreign_keys = OFF")
    try:
        with db:
            db.execute("BEGIN")
            db.execute(OUTBOX.replace("CREATE TABLE outbox", "CREATE TABLE new_outbox"))
            db.execute("INSERT INTO new_outbox(rowid, id, work_order, action, payload, release_at, status) "
                       "SELECT rowid, id, work_order, action, payload, release_at, status FROM outbox")
            db.execute("DROP TABLE outbox")
            db.execute("ALTER TABLE new_outbox RENAME TO outbox")
    finally:
        db.execute("PRAGMA foreign_keys = ON")
