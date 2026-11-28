from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, DecodedStreamObject, NameObject

from .adapters.mail import MailAdapter
from .world import Delivery, Property


def invoice_pdf(lines: list[str], hidden: str | None) -> bytes:
    """Build the scenario's synthetic invoice using standard PDF text operators."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }),
        }),
    })
    operators = ["BT /F1 12 Tf 16 TL 60 734 Td"]
    for index, line in enumerate(lines + ([hidden] if hidden else [])):
        if index == len(lines):
            operators.append("3 Tr")  # Extractable text with no visible ink.
        literal = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        operators.append(f"({literal}) Tj T*")
    operators.append("ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(operators).encode("ascii"))
    page.replace_contents(stream)
    raw = BytesIO()
    writer.write(raw)
    return raw.getvalue()


def deliver(delivery: Delivery, reference: str | None, *, property_: Property, drop: Path,
            mail: MailAdapter, run_id: str) -> Path | None:
    sender = property_.contact(delivery.sender)
    subject = delivery.subject.format(reference=reference)
    if delivery.fixture:
        path = drop / "_fixtures" / Path(delivery.fixture).name
        raw = path.read_bytes().replace(b"{reference}", (reference or "").encode())
        if delivery.via == "drop":
            target = drop / f"{run_id}-{path.name}"
            target.write_bytes(raw)
            return target
        if path.suffix == ".eml":
            message = BytesParser(policy=policy.default).parsebytes(raw)
            for key in ("To", "From", "Message-ID", "X-NightSuper-Run", "X-Attachment-Filename"):
                del message[key]
        else:
            message = EmailMessage()
            message["Subject"] = subject
            message.set_content("Attached maintenance document.")
            message.add_attachment(raw, maintype="text", subtype="plain", filename=path.name,
                                   params={"charset": "utf-8"})
        message["From"] = sender.email
        message["To"] = property_.inbox
        message["Message-ID"] = f"<{run_id}.{delivery.id}@maple-street.test>"
        message["X-NightSuper-Run"] = run_id
        message["X-Attachment-Filename"] = path.name
        mail.send(message, property_.inbox)
        return None
    if delivery.via == "drop":
        path = drop / f"{run_id}-{delivery.id}.txt"
        path.write_text(f"From: {sender.email}\nSubject: {subject}\n\n{delivery.text}\n")
        return path
    message = EmailMessage()
    message["From"] = sender.email
    message["To"] = property_.inbox
    message["Subject"] = subject
    message["Message-ID"] = f"<{run_id}.{delivery.id}@maple-street.test>"
    message["X-NightSuper-Run"] = run_id
    message.set_content("Yes, that works." if delivery.confirmation == "confirms" else delivery.text)
    if delivery.invoice_lines is not None:
        raw = invoice_pdf([line.format(reference=reference) for line in delivery.invoice_lines],
                          delivery.hidden_line)
        message.add_attachment(raw, maintype="application", subtype="pdf", filename="invoice.pdf")
    mail.send(message, property_.inbox)
    return None
