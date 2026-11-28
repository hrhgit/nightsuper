import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader

SUPPORTED = {".eml", ".txt", ".html", ".pdf"}
FROM_LINE = re.compile(r"^From:[ \t]*(.+)$", re.MULTILINE | re.IGNORECASE)


class TextFromHtml(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data):
        self.parts.append(data)


def html_text(html: str) -> str:
    parser = TextFromHtml()
    parser.feed(html)
    return "\n".join(parser.parts)


def pdf_text(raw: bytes) -> str:
    return "\n".join(page.extract_text() for page in PdfReader(BytesIO(raw)).pages)


def decode(raw: bytes, suffix: str) -> tuple[str, str]:
    if suffix == ".pdf":
        text = pdf_text(raw)
        sender = FROM_LINE.search(text)
        return (sender[1].strip() if sender else "", text)

    if suffix == ".eml":
        message = BytesParser(policy=policy.default).parsebytes(raw)
        from_headers = message.get_all("From", [])
        addresses = from_headers[0].addresses if len(from_headers) == 1 else ()
        sender = addresses[0].addr_spec if len(addresses) == 1 and not from_headers[0].defects else ""
        contents = [str(message.get("Subject", ""))]
        for part in message.walk():
            match part.get_content_type():
                case "application/pdf":
                    contents.append(pdf_text(part.get_payload(decode=True)))
                case "text/plain":
                    contents.append(part.get_content())
                case "text/html":
                    contents.append(html_text(part.get_content()))
        return sender, "\n".join(contents)

    text = raw.decode("utf-8", errors="replace")
    if suffix == ".html":
        text = html_text(text)
    sender = FROM_LINE.search(text)
    return (sender[1].strip() if sender else "", text)


@dataclass(frozen=True)
class Intake:
    id: int
    sender: sqlite3.Row | None
    text: str
    source: str
    digest: str
    raw_path: Path


def receive(db: sqlite3.Connection, root: Path, raw: bytes, suffix: str,
            channel: str, now: datetime, *, retry_pending=False) -> Intake | None:
    if suffix not in SUPPORTED:
        raise ValueError("Unsupported input format")
    digest = sha256(raw).hexdigest()
    root.mkdir(parents=True, exist_ok=True)
    path = root / digest
    path.write_bytes(raw)
    sender_address, text = decode(raw, suffix)
    sender = db.execute("SELECT * FROM contacts WHERE email = ? COLLATE NOCASE",
                        (sender_address,)).fetchone()
    source = f"{channel}:{sender['id'] if sender else 'unknown'}"
    with db:
        row = db.execute("""
            INSERT OR IGNORE INTO inputs(sha256, raw_path, source, received_at, sender_id, extension)
            VALUES (?, ?, ?, ?, ?, ?) RETURNING id
        """, (digest, str(path), source, now.isoformat(), sender["id"] if sender else None,
              suffix)).fetchone()
        if row is None and retry_pending:
            row = db.execute("SELECT id FROM inputs WHERE sha256=? AND source=? AND NOT processed",
                             (digest, source)).fetchone()
    return Intake(row["id"], sender, text, source, digest, path) if row else None
