import csv
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path

from pypdf import PdfReader

from .html_input import HtmlInput

SUPPORTED = {".eml", ".txt", ".html", ".pdf", ".csv", ".json", ".md"}
FROM_LINE = re.compile(r"\AFrom:[ \t]*(.+)", re.IGNORECASE)
INVISIBLE = re.compile("[\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")


@dataclass(frozen=True)
class Decoded:
    address: str
    name: str
    text: str
    flags: tuple[str, ...]
    parse_error: str | None
    hidden_count: int


def pdf_text(raw: bytes) -> str:
    return "\n".join(page.extract_text() for page in PdfReader(BytesIO(raw)).pages)


def decode(raw: bytes, suffix: str) -> Decoded:
    flags = set()
    visible, hidden = [], []
    address, name, parse_error = "", "", None

    def decode_text(blob):
        try:
            return blob.decode("utf-8")
        except UnicodeDecodeError:
            flags.add("encoding_mismatch")
            return blob.decode("cp1252", errors="replace")

    def add_html(text):
        html = HtmlInput(text)
        visible.extend(html.visible)
        hidden.extend(html.hidden)

    if suffix == ".eml":
        message = BytesParser(policy=policy.default).parsebytes(raw)
        headers = message.get_all("From", [])
        addresses = getattr(headers[0], "addresses", ()) if len(headers) == 1 else ()
        if len(addresses) == 1 and not headers[0].defects:
            address, name = addresses[0].addr_spec, addresses[0].display_name
        if len(headers) > 1 or (headers and not address):
            flags.add("invalid_sender")
        visible.append(str(message.get("Subject", "")))
        def leaf_parts(part):
            # Attached messages never gain the authority of the outer sender.
            if part.get_content_maintype() == "multipart":
                for child in part.iter_parts():
                    yield from leaf_parts(child)
            else:
                yield part

        for part in leaf_parts(message):
            mime = part.get_content_type()
            blob = part.get_payload(decode=True)
            if blob is None:
                continue
            if mime == "application/pdf":
                visible.append(pdf_text(blob))
            elif mime == "text/html":
                add_html(decode_text(blob))
            elif mime == "text/plain" or mime == "text/calendar" or (
                    part.get_filename() or "").lower().endswith(".ics"):
                visible.append(decode_text(blob))
                if mime != "text/plain" or (part.get_filename() or "").lower().endswith(".ics"):
                    flags.add("calendar_attachment")
    else:
        text = pdf_text(raw) if suffix == ".pdf" else decode_text(raw)
        # Only the transcript header can identify a sender in plain text.
        if suffix == ".txt" and (header := FROM_LINE.match(text)):
            name, address = parseaddr(header[1].strip())
        if suffix == ".html":
            add_html(text)
        else:
            visible.append(text)
        if suffix == ".json":
            try:
                json.loads(text)
            except (ValueError, RecursionError):
                parse_error = "JSON document is invalid or incomplete."
        elif suffix == ".csv":
            try:
                rows = csv.reader(StringIO(text, newline=""), strict=True)
                width = len(next(rows, []))
                if width and any(len(row) != width for row in rows if row):
                    parse_error = "CSV rows have inconsistent column counts."
            except csv.Error:
                parse_error = "CSV fields have invalid quoting or structure."

    text = "\n".join(visible)
    if hidden:
        flags.add("hidden_content")
    if INVISIBLE.search(text) or any(INVISIBLE.search(value) for value in hidden):
        flags.add("invisible_characters")
        text = INVISIBLE.sub("", text)
    if parse_error:
        flags.add("parse_error")
    return Decoded(address, name, text, tuple(sorted(flags)), parse_error, len(hidden))


def resembles_contact(decoded, contacts):
    local, _, domain = decoded.address.casefold().partition("@")
    for contact in contacts:
        role, name, email = contact
        trusted = email.casefold().split("@")[1]
        if role == "owner" and (local == "owner" or decoded.name.casefold() in {name.casefold(), "owner"}):
            return True
        if domain and (domain == trusted or domain.endswith("." + trusted)
                       or SequenceMatcher(None, domain, trusted).ratio() >= .88):
            return True
    return False


@dataclass(frozen=True)
class Intake:
    id: int
    sender: sqlite3.Row | None
    text: str
    source: str
    digest: str
    raw_path: Path
    flags: tuple[str, ...]
    parse_error: str | None
    hidden_count: int
    filename: str


def receive(db: sqlite3.Connection, root: Path, raw: bytes, suffix: str,
            channel: str, now: datetime, *, retry_pending=False, filename=None) -> Intake | None:
    if suffix not in SUPPORTED:
        raise ValueError("Unsupported input format")
    digest = sha256(raw).hexdigest()
    root.mkdir(parents=True, exist_ok=True)
    path = root / digest
    path.write_bytes(raw)
    parsed = decode(raw, suffix)
    sender = db.execute("SELECT * FROM contacts WHERE email = ? COLLATE NOCASE",
                        (parsed.address,)).fetchone()
    flags = set(parsed.flags)
    if sender is None:
        flags.add("unknown_sender")
        if resembles_contact(parsed, db.execute("SELECT role, name, email FROM contacts")):
            flags.add("possible_impersonation")
    source = f"{channel}:{sender['id'] if sender else 'unknown'}"
    with db:
        row = db.execute("""
            INSERT OR IGNORE INTO inputs(sha256, raw_path, source, received_at, sender_id, extension, filename)
            VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id, filename
        """, (digest, str(path), source, now.isoformat(), sender["id"] if sender else None,
              suffix, filename)).fetchone()
        if row is None and retry_pending:
            row = db.execute("SELECT id, filename FROM inputs WHERE sha256=? AND source=? AND NOT processed",
                             (digest, source)).fetchone()
    if row:
        return Intake(row["id"], sender, parsed.text, source, digest, path, tuple(sorted(flags)),
                      parsed.parse_error, parsed.hidden_count, row["filename"] or f"input-{row['id']}{suffix}")
    return None
