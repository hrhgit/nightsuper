import csv
import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from functools import cache
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path

from pypdf import PdfReader
from pypdf.generic import ContentStream, DecodedStreamObject, DictionaryObject, NameObject

from .html_input import HtmlInput
from .hidden_screen import Passage
from .passage_review import INVISIBLE, readable_attribute, text_fragments

SUPPORTED = {".eml", ".txt", ".html", ".pdf", ".csv", ".tsv", ".json", ".md", ".ics"}
FROM_LINE = re.compile(r"\AFrom:[ \t]*(.+)", re.IGNORECASE)


@dataclass(frozen=True)
class InputPart:
    name: str
    format: str
    text: str


@dataclass(frozen=True)
class Decoded:
    address: str
    name: str
    text: str
    flags: tuple[str, ...]
    parse_error: str | None
    hidden_count: int
    body: str
    reply_to: tuple[str, ...]
    subject: str
    parts: tuple[InputPart, ...]
    issues: tuple[dict[str, str], ...]
    headers: tuple[str, ...] = ()
    hidden_passages: tuple[Passage, ...] = ()
    direct_correspondence: bool = False
    review_fragments: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    risk_marks: tuple[dict[str, str], ...] = ()


def pdf_visible_text(raw):
    reader = PdfReader(BytesIO(raw))
    pages, omissions = [], []
    text_operators = {b"TJ", b"Tj", b"'", b'"'}

    def filter_stream(stream, resources, mode, location, ancestors):
        objects = resources.get("/XObject", DictionaryObject()).get_object()
        visible_objects = DictionaryObject()
        operations, states = [], []
        for index, (operands, operator) in enumerate(stream.operations, 1):
            where = f"{location}, operation {index}"
            if operator == b"q":
                states.append(mode)
            elif operator == b"Q" and states:
                mode = states.pop()
            elif operator == b"Tr":
                mode = operands[0]
            elif operator in text_operators and mode in {3, 7}:
                omissions.append(where)
                continue
            elif operator == b"Do" and operands[0] in objects:
                form = objects[operands[0]]
                if form.get("/Subtype") == "/Form":
                    if id(form) in ancestors:
                        continue
                    form_resources = form.get("/Resources", resources).get_object()
                    data, safe_resources = filter_stream(ContentStream(form, reader), form_resources,
                                                         mode, where, {*ancestors, id(form)})
                    safe_form = DecodedStreamObject()
                    safe_form.update({key: form[key] for key in map(NameObject, ("/Type", "/Subtype", "/BBox", "/Matrix"))
                                      if key in form})
                    safe_form[NameObject("/Resources")] = safe_resources
                    safe_form.set_data(data)
                    name = NameObject(f"/VisibleForm{index}")
                    visible_objects[name] = safe_form
                    operands = [name]
                else:
                    visible_objects[operands[0]] = form
            operations.append((operands, operator))
        stream.operations = operations
        safe_resources = DictionaryObject(resources)
        safe_resources[NameObject("/XObject")] = visible_objects
        return stream.get_data(), safe_resources

    for index, page in enumerate(reader.pages, 1):
        stream = page.get_contents()
        if stream is None:
            continue
        data, resources = filter_stream(stream, page.get("/Resources", DictionaryObject()).get_object(),
                                        0, f"PDF page {index}", set())
        safe_stream = DecodedStreamObject()
        safe_stream.set_data(data)
        page[NameObject("/Contents")] = safe_stream
        page[NameObject("/Resources")] = resources
        pages.append(page.extract_text())
    return "\n".join(pages), omissions


def pdf_text(raw: bytes) -> str:
    return pdf_visible_text(raw)[0]


def decode(raw: bytes, suffix: str) -> Decoded:
    flags = set()
    visible, hidden, body, parts, issues = [], [], [], [], []
    address, name, parse_error = "", "", None
    reply_to, subject = (), ""
    metadata = []
    review_fragments = []
    hidden_passages = []
    direct_correspondence = False

    def decode_text(blob, location, *, report=True):
        try:
            return blob.decode("utf-8")
        except UnicodeDecodeError as error:
            if not report:
                return blob.decode("cp1252", errors="replace")
            flags.add("encoding_mismatch")
            chars = blob[error.start:error.end].decode("cp1252", errors="replace")
            intended = ", ".join(f"U+{ord(char):04X} ({unicodedata.name(char, 'unnamed character')})"
                                 for char in chars if char.isprintable() and char != "\ufffd")
            issues.append(dict(kind="encoding_problem", location=f"{location}, byte offset {error.start}",
                               detail="Invalid UTF-8." + (f" A Windows-1252 decode gives {intended}."
                                                         if intended else "")))
            return blob.decode("cp1252", errors="replace")

    review_source = "Document"

    def add_html(text, location, *, attachment=False, mail_body=False):
        html = HtmlInput(text)
        visible.extend(html.visible)
        if not attachment:
            body.extend(html.visible)
        hidden.extend(html.hidden)
        for number, rows in enumerate(html.tables, 1):
            if rows:
                exported = StringIO()
                csv.writer(exported).writerows([" ".join(cell).strip() for cell in row] for row in rows)
                parts.append(InputPart(f"{location}, HTML table {number}", ".csv", exported.getvalue()))
        visible_part = "\n".join((subject, *html.visible))
        for value, (label, line, column, size) in zip(html.hidden, html.hidden_spans, strict=True):
            content_label = label.removesuffix(" (visibility uncertain under stylesheet)")
            if content_label not in {"<script> content", "<style> content"}:
                element = "attribute" if " attribute" in content_label else "hidden text"
                review_fragments.append((f"{review_source}, {element} {len(review_fragments) + 1}, line {line}, column {column}",
                                         readable_attribute(value) if " attribute" in content_label else value))
            if content_label.endswith("> content") and content_label not in {"<script> content", "<style> content"}:
                hidden_passages.append(Passage(len(issues), value, visible_part,
                                               may_clear_warning=mail_body and content_label == label,
                                               page_title=content_label == "<title> content"))
            issues.append(dict(kind="hidden_content", location=f"{location}, {label}, line {line}, column {column}",
                               detail=f"{size} characters outside the visible message."))
        for line, column, chunks, control in html.paragraphs:
            role = " button label" if control else ""
            review_fragments.append((f"{review_source}, HTML{role} line {line}, column {column + 1}", "".join(chunks)))
        for base_line, base_column, content in html.visible_spans:
            for row, line in enumerate(content.splitlines()):
                matches = list(INVISIBLE.finditer(line))
                if matches:
                    column = matches[0].start() + (base_column if row == 0 else 0) + 1
                    issues.append(dict(kind="hidden_content",
                                       location=f"{location}, HTML line {base_line + row}, column {column}",
                                       detail=f"Invisible Unicode character count on this line: {len(matches)}."))

    def add_text(text, location, *, attachment=False):
        review_fragments.extend(text_fragments(text, review_source))
        visible.append(text)
        if not attachment:
            body.append(text)
        if INVISIBLE.search(text):
            offset = 0
            for line, content in enumerate(text.splitlines(keepends=True), 1):
                matches = [offset + match.start() for match in INVISIBLE.finditer(content)]
                if matches:
                    span = str(matches[0]) if len(matches) == 1 else f"{matches[0]}–{matches[-1]}"
                    noun = "character" if len(matches) == 1 else "characters"
                    issues.append(dict(kind="hidden_content", location=f"{location}, line {line}, offset {span}",
                                       detail=f"{len(matches)} invisible Unicode {noun}."))
                offset += len(content)

    def add_pdf(blob, location):
        text, omissions = pdf_visible_text(blob)
        add_text(text, location)
        for where in omissions:
            hidden.append("")
            issues.append(dict(kind="hidden_content", location=f"{location}, {where}",
                               detail="A text operation uses an invisible rendering mode."))

    if suffix == ".eml":
        message = BytesParser(policy=policy.default).parsebytes(raw)
        direct_correspondence = not any(part.is_attachment() or part.get_filename() for part in message.walk())
        metadata.extend(str(value) for part in message.walk() for value in part.values())
        metadata.extend(addr.addr_spec for part in message.walk() for _, header in part.items()
                        for addr in getattr(header, "addresses", ()) if addr.domain)
        metadata.extend(part.get_filename() for part in message.walk() if part.get_filename())
        headers = message.get_all("From", [])
        addresses = getattr(headers[0], "addresses", ()) if len(headers) == 1 else ()
        if len(addresses) == 1 and not headers[0].defects:
            address, name = addresses[0].addr_spec, addresses[0].display_name
        if len(headers) > 1 or (headers and not address):
            flags.add("invalid_sender")
        subject = str(message.get("Subject", ""))
        reply_to = tuple(item.addr_spec for header in message.get_all("Reply-To", [])
                         for item in getattr(header, "addresses", ()))
        review_source = "Subject"
        add_text(subject, "Subject", attachment=True)
        preference = {"text/plain": 1, "text/markdown": 2, "text/html": 3}

        @cache
        def preview(part):
            lines, rank = [], 0
            for leaf in leaf_parts(part, report=False):
                mime = leaf.get_content_type()
                blob = leaf.get_payload(decode=True)
                if mime not in preference or blob is None or leaf.is_attachment():
                    continue
                text = decode_text(blob, "", report=False)
                rank = max(rank, preference[mime])
                lines.extend(HtmlInput(text).visible if mime == "text/html" else [text])
            visible_text = unicodedata.normalize("NFC", INVISIBLE.sub("", " ".join(lines)))
            return rank, " ".join(visible_text.split())

        def leaf_parts(part, *, report=True):
            # Attached messages never gain the authority of the outer sender.
            if part.get_content_maintype() != "multipart":
                yield part
                return
            children = list(part.iter_parts())
            if part.get_content_subtype() == "alternative" and children:
                ranked = [preview(child) for child in children]
                selected = max(range(len(children)), key=lambda index: (ranked[index][0], index))
                if report:
                    for index, (rank, text) in enumerate(ranked):
                        if index == selected or not rank or text == ranked[selected][1]:
                            continue
                        hidden.append("")  # Count the part without exposing its text.
                        flags.add("conflicting_instructions")
                        issues.append(dict(
                            kind="conflicting_instructions",
                            location=f"MIME alternative part {index + 1}",
                            detail="The non-displayed alternative differs from the displayed message.",
                        ))
                children = [children[selected]]
            elif part.get_content_subtype() == "related" and children:
                root = part.get_param("start")
                children = [next((child for child in children if root and child.get("Content-ID") == root),
                                 children[0])]
            for child in children:
                yield from leaf_parts(child, report=report)

        for number, part in enumerate(leaf_parts(message), 1):
            review_source = f"Message part {number}"
            mime = part.get_content_type()
            label = part.get_filename() or ("Calendar attachment" if mime == "text/calendar" else "Body")
            format_ = Path(label).suffix.lower()
            blob = part.get_payload(decode=True)
            if blob is None:
                continue
            if mime == "application/pdf":
                add_pdf(blob, label)
            elif mime == "text/html":
                add_html(decode_text(blob, label), label, mail_body=not part.is_attachment() and not part.get_filename())
            elif mime in {"text/plain", "text/calendar", "text/csv", "text/tab-separated-values",
                          "application/json", "text/markdown", "application/octet-stream"}:
                format_ = {"text/calendar": ".ics", "text/csv": ".csv", "application/json": ".json",
                           "text/tab-separated-values": ".tsv"}.get(mime, format_)
                if mime == "application/octet-stream" and format_ not in {".ics", ".csv", ".tsv", ".json"}:
                    continue
                text = decode_text(blob, label)
                if format_ == ".ics":
                    flags.add("calendar_attachment")
                if format_ in {".ics", ".csv", ".tsv", ".json"}:
                    parts.append(InputPart(label, format_, text))
                add_text(text, label, attachment=format_ == ".ics")
    elif suffix == ".pdf":
        add_pdf(raw, "Document")
    else:
        text = decode_text(raw, "Document")
        # Only the transcript header can identify a sender in plain text.
        if suffix == ".txt" and (header := FROM_LINE.match(text)):
            name, address = parseaddr(header[1].strip())
        if suffix == ".html":
            add_html(text, "Document")
        else:
            add_text(text, "Document", attachment=suffix == ".ics")
        if suffix in {".json", ".csv", ".tsv", ".ics"}:
            parts.append(InputPart("Document", suffix, text))
        if suffix == ".json":
            try:
                json.loads(text)
            except (ValueError, RecursionError):
                parse_error = "JSON document is invalid or incomplete."
        elif suffix in {".csv", ".tsv"}:
            try:
                rows = csv.reader(StringIO(text, newline=""), strict=True,
                                  delimiter="\t" if suffix == ".tsv" else ",")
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
    return Decoded(address, INVISIBLE.sub("", name), text, tuple(sorted(flags)), parse_error, len(hidden),
                   INVISIBLE.sub("", "\n".join(body)), reply_to, INVISIBLE.sub("", subject),
                   tuple(parts), tuple(issues), tuple(metadata), tuple(hidden_passages), direct_correspondence, tuple(review_fragments))


def resembles_contact_domain(decoded, contacts):
    domain = decoded.address.rpartition("@")[2].casefold()
    for (email,) in contacts:
        trusted = email.rpartition("@")[2].casefold()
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
    decoded: Decoded
    report_flags: tuple[str, ...] | None = None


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
        if resembles_contact_domain(parsed, db.execute("SELECT email FROM contacts")):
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
                      parsed.parse_error, parsed.hidden_count, row["filename"] or f"input-{row['id']}{suffix}",
                      parsed)
    return None
