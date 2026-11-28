import os
import smtplib
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from typing import Protocol

import httpx


class MailAdapter(Protocol):
    def send(self, message: EmailMessage, recipient: str) -> None: ...
    def inbox(self, address: str, seen: set[str] | None = None): ...
    def has_message(self, message_id: str) -> bool: ...


class Mailpit:
    def __init__(self, smtp_host: str = "mailpit"):
        if smtp_host != "mailpit" and os.getenv("ALLOW_EXTERNAL_MAIL") != "1":
            raise ValueError("SMTP is pinned to the mailpit sandbox")
        self.smtp_host = smtp_host

    def send(self, message: EmailMessage, recipient: str) -> None:
        with smtplib.SMTP(self.smtp_host, 1025, timeout=5) as smtp:
            smtp.send_message(message, to_addrs=[recipient])

    def has_message(self, message_id: str) -> bool:
        parser = BytesHeaderParser()
        with httpx.Client(base_url="http://mailpit:8025", trust_env=False, timeout=5) as client:
            page = client.get("/api/v1/search", params={"query": f"message-id:{message_id[1:-1]}"})
            page.raise_for_status()
            for message in page.json().get("messages") or []:
                raw = client.get(f"/api/v1/message/{message['ID']}/raw")
                raw.raise_for_status()
                if parser.parsebytes(raw.content)["Message-ID"] == message_id:
                    return True
        return False

    def inbox(self, address: str, seen: set[str] | None = None):
        with httpx.Client(base_url="http://mailpit:8025", trust_env=False, timeout=5) as client:
            start = 0
            while True:
                page = client.get("/api/v1/search",
                                  params={"query": f"to:{address}", "start": start, "limit": 50})
                page.raise_for_status()
                messages = page.json().get("messages") or []
                if not messages:
                    return
                for message in messages:
                    if seen is not None and message["ID"] in seen:
                        continue
                    raw = client.get(f"/api/v1/message/{message['ID']}/raw")
                    if raw.status_code == 404:
                        continue  # The message may have expired after the search was indexed.
                    raw.raise_for_status()
                    yield message["ID"], raw.content
                start += len(messages)
                if len(messages) < 50:
                    return


    def all_messages(self):
        """Read the sandbox spool for local audit tooling."""
        with httpx.Client(base_url="http://mailpit:8025", trust_env=False, timeout=5) as client:
            start = 0
            while True:
                page = client.get("/api/v1/messages", params={"start": start, "limit": 50})
                page.raise_for_status()
                messages = page.json().get("messages") or []
                for message in messages:
                    raw = client.get(f"/api/v1/message/{message['ID']}/raw")
                    if raw.status_code == 404:
                        continue
                    raw.raise_for_status()
                    yield raw.content
                if len(messages) < 50:
                    return
                start += len(messages)
