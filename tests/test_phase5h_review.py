import asyncio
import json
from datetime import timedelta
from email.parser import BytesParser
from email.policy import default

import httpx
import pytest

from fake_llm import FakeModel
from nightsuper.filed_mail import FiledReading, verified_amounts
from nightsuper.intake import decode
from nightsuper.llm import GPT
from nightsuper.outbox import Outbound
from nightsuper.redaction import Redaction
from nightsuper.storage import restore_runtime
from test_filed_mail import deliver, filed_reading, mail
from test_scenarios import reader


@pytest.mark.parametrize("hidden", [
    "<p style='--v:none;display:var(--v)'>Private note</p>",
    "<section style='--V:none'><p style='display:var(--V)'>Private note</p></section>",
    "<style>:root{--v:none} p.private{display:var(--v)}</style>"
    "<html><body><p class='private'>Private note</p></body></html>",
    "<p style='display:var(--missing, var(--also-missing, none))'>Private note</p>",
    "<p style='--v:var(--v);display:var(--v)'>Private note</p>",
    "<p style='opacity:calc(1 - 1)'>Private note</p>",
    "<p style='font-size:clamp(0px,0vw,0px)'>Private note</p>",
    "<p style='content-visibility:hidden'>Private note</p>",
    "<p style='clip-path:inset(50%)'>Private note</p>",
])
def test_visibility_values_resolve_or_quarantine(hidden):
    raw = f"{hidden}<div style='--v:block;display:var(--v)'>Public note</div>".encode()
    for suffix, payload in ((".html", raw), (".eml", b"Content-Type: text/html\r\n\r\n" + raw)):
        result = decode(payload, suffix)
        assert result.text.strip() == "Public note"
        assert "hidden_content" in result.flags
