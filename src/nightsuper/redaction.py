"""Remove opaque values from model input before it reaches a provider."""
import json
import re
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from math import log2

# The bank line is a recognized invoice field, shared with local invoice verification.
BANK_LINE = re.compile(r"^[ \t]*(?:Payee )?Bank account:[ \t]*([0-9 -]+?)[ \t]*$", re.I | re.M)
PLACEHOLDER = re.compile(r"⟦[SBEU][0-9]+⟧")
ATOM = r"[\w!#$%&'*+/=?^`{|}~-]+"
QUOTED_LOCAL = r'"(?:[^"\\\r\n]|\\[^\r\n])*"'
MAIL_DOMAIN = r"(?:[\w](?:[\w-]*[\w])?\.)*[\w](?:[\w-]*[\w])?|\[[^\[\]\r\n]+\]"
ADDRESS = re.compile(rf'(?:{QUOTED_LOCAL}|{ATOM}(?:\.{ATOM})*)@(?:{MAIL_DOMAIN})', re.I)
URL = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.)[^\s<>\"']+|\b(?:[a-z0-9-]+\.)+[a-z]{2,}/[^\s<>\"']*", re.I)
CURRENCY_MARK = re.compile(r"[$€£¥]|\b(?:USD|CAD|AUD|EUR|GBP|JPY|CHF|NZD)\b")
MONEY_NUMBER = r"(\d+(?:,\d{3})*(?:\.\d+)?)"
MONEY_PREFIX = re.compile(rf"(?:{CURRENCY_MARK.pattern})[ \t]*[+-]?{MONEY_NUMBER}(?![\w.,]\d|\w)")
MONEY_SUFFIX = re.compile(rf"(?<![\w.,]){MONEY_NUMBER}[ \t]*(?:{CURRENCY_MARK.pattern})(?!\w)")
AMOUNT_LABEL = r"(?:invoice )?(?:balance|amount(?: due)?|subtotal|total(?: due)?|fee)[ \t]*:[ \t]*"
HEADED_AMOUNT = re.compile(rf"[ \t]*(?:{AMOUNT_LABEL})?([0-9]+)(?:\.[0-9]+)?[ \t]*", re.I)
AMOUNT_ASSIGNMENT = re.compile(rf"[ \t]*{AMOUNT_LABEL}", re.I)
MONEY_HEADING = re.compile(r"^[ \t]*(?:[$€£¥]|USD|CAD|AUD|EUR|GBP|JPY|CHF|NZD)[ \t]*$")
IBAN = re.compile(r"\b[A-Z]{2}[0-9]{2}(?:[A-Z0-9]{11,30}|(?: [A-Z0-9]{4}){2,7} [A-Z0-9]{1,4})\b")
NUMBERED_DOCUMENT = re.compile(r"[0-9]+(?:-[a-z]+)+(?:\.[a-z]+)+")
BANK_ALIAS = re.compile(r"⟦B[0-9]+⟧")
WORK_ORDER = re.compile(r"WO-[a-f0-9]{12}-[0-9]+", re.I)
DATE_TIME = re.compile(r"[0-9]{4}[-/][0-9]{1,2}[-/][0-9]{1,2}(?:T[0-9:.+-]+Z?|T[0-9]{2})?")
PHONE = re.compile(r"(?<!\w)(?:\+1[ .-]?)?(?:\([0-9]{3}\)[ .-]?|[0-9]{3}[ .-])[0-9]{3}[ .-][0-9]{4}(?!\w)")
DIGITS = re.compile(r"(?<![\w$£€¥+./:-])(?:[0-9][ -]?){7,}[0-9](?![\w./:-])")
TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-_./+][A-Za-z0-9]+)*={0,2}")
KEY_SHAPES = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\b(?:sk|pk)[-_][A-Za-z0-9_-]{12,}"
    r"|\b[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
ASSIGNMENT = re.compile(
    r"""(?:^[ \t]*[\w][\w .-]*?[=:]|\b[\w.-]+=(?!=)|"[\w .-]+"[ \t]*:|\bthe[ \t]+[\w-]+(?:[ \t]+[\w-]+)*?[ \t]+is)"""
    r"""[ \t]*["'`]?([A-Za-z0-9]+(?:[-_./+][A-Za-z0-9]+)*={0,2})(?![\w/+-]|\.[\w])""",
    re.I | re.M,
)


DELIMITED_FIELDS = {
    delimiter: re.compile(rf'(?:^|{delimiter})(?:"(?P<quoted>(?:[^"]|"")*)"|(?P<bare>[^{delimiter}"]*))')
    for delimiter in (",", "\t")
}
AMOUNT_CELL = re.compile(r"\s*([0-9]+)(?:\.[0-9]+)?\s*")


def currency_positions(text):
    private_assignments = {match.start(1) for match in ASSIGNMENT.finditer(text)
                           if not AMOUNT_ASSIGNMENT.fullmatch(text[match.start():match.start(1)])}
    positions = {match.start(1) for match in MONEY_PREFIX.finditer(text)}
    positions.update(match.start(1) for match in MONEY_SUFFIX.finditer(text)
                     if match.start(1) not in private_assignments)
    offset, under_heading, columns, delimiter = 0, False, set(), None
    for line in text.splitlines(keepends=True):
        if not line.strip():
            under_heading, columns, delimiter = False, set(), None
        if MONEY_HEADING.fullmatch(line.rstrip("\r\n")):
            under_heading = True
        if under_heading and (amount := HEADED_AMOUNT.fullmatch(line.rstrip("\r\n"))):
            positions.add(amount.start(1) + offset)

        detected = delimiter or ("\t" if "\t" in line else ",")
        if detected in line:
            fields = [(match.group(group), match.start(group))
                      for match in DELIMITED_FIELDS[detected].finditer(line.rstrip("\r\n"))
                      for group in ("quoted" if match["quoted"] is not None else "bare",)]
            if columns:
                for index in columns:
                    if index < len(fields) and (number := AMOUNT_CELL.fullmatch(fields[index][0])):
                        positions.add(offset + fields[index][1] + number.start(1))
            elif len(fields) > 1 and not any(AMOUNT_CELL.fullmatch(value) for value, _ in fields):
                columns = {index for index, (value, _) in enumerate(fields) if CURRENCY_MARK.search(value)}
                if columns:
                    delimiter = detected
        offset += len(line)
    return positions


def compact_date(value):
    if len(value) != 8 or not value.isascii() or not value.isdigit():
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return value.startswith(("19", "20"))


def opaque_class(value, *, labeled=False):
    if WORK_ORDER.fullmatch(value) or DATE_TIME.fullmatch(value) or PHONE.fullmatch(value) or compact_date(value):
        return None
    if re.fullmatch(r"[0-9]+(?:[.,][0-9]+)?", value):
        return "short_code" if labeled and value.isdigit() and 5 <= len(value) <= 8 else None
    segments = re.split(r"[-_]", value)
    if len(segments) >= 3 and len(value) >= 12 and (value.isupper() or any(char.isdigit() for char in value)):
        return "opaque_reference"
    if labeled and len(segments) >= 3 and len(value) >= 12 and all(segment.isalpha() for segment in segments):
        return "passphrase"
    if not value.isalpha() or any(char.isupper() for char in value[1:]):
        counts = Counter(value)
        entropy = sum(-count / len(value) * log2(count / len(value)) for count in counts.values())
        if (len(value) >= 16 and entropy >= 3.4 and
                (any(char.isdigit() for char in value) or
                 (value.isalnum() and re.search(r"[a-z][A-Z]", value)))):
            return "opaque_token"
        if labeled and len(value) >= 8 and entropy >= 2.6 and any(char in value for char in "_+/="):
            return "opaque_token"
    return None


def unlabeled_tokens(text, assignments):
    # An assignment's key is context for its redacted value. In particular,
    # a long uppercase identifier can be a field name rather than a token.
    labels = iter((match.start(), match.start(1)) for match in assignments)
    label = next(labels, None)
    for token in TOKEN.finditer(text):
        while label and label[1] <= token.start():
            label = next(labels, None)
        label_word = re.fullmatch(r"[A-Za-z_]+=?", token.group())
        if label_word and label and label[0] <= token.start() and token.end() <= label[1]:
            continue
        yield token


class Redaction:
    """Aliases are stable across calls for one intake and discarded after processing."""

    def __init__(self, protected=(), configured=()):
        self.protected = set(protected)
        self._protected_folded = {value.casefold() for value in self.protected}
        self.configured = tuple(configured)
        self.aliases = {}
        self.values = {}
        self.classes = Counter()

    def collect(self, text, *, metadata=False):
        money_offsets = currency_positions(text)
        spans = [(match.start(1), match.end(1), "bank_account") for match in BANK_LINE.finditer(text)]
        spans.extend((match.start(), match.end(), "credential") for match in KEY_SHAPES.finditer(text))
        spans.extend((match.start(), match.end(), "account_like") for match in IBAN.finditer(text))
        for value in self.configured:
            spans.extend((match.start(), match.end(), "credential")
                         for match in re.finditer(re.escape(value), text))
        spans.extend((match.start(), match.end(), "account_like") for match in DIGITS.finditer(text)
                     if not (compact_date(match.group()) or DATE_TIME.fullmatch(match.group())
                             or self.protected_phone(match.group()) or match.start() in money_offsets))
        assignments = list(ASSIGNMENT.finditer(text))
        spans.extend((match.start(1), match.end(1), kind) for match in assignments
                     if match.start(1) not in money_offsets and (kind := opaque_class(match[1], labeled=True)))
        spans.extend((match.start(), match.end(), kind) for match in unlabeled_tokens(text, assignments)
                     if (kind := opaque_class(match.group())))
        # Replace whole references, including any credential embedded in a URL.
        spans.extend((match.start(), match.start() + len(match.group().rstrip(".,;)>")), "url")
                     for match in URL.finditer(text))
        spans.extend((match.start(), match.end(), "address") for match in ADDRESS.finditer(text))
        end = 0
        for first, last, kind in sorted(spans, key=lambda item: (item[0], -item[1])):
            if first < end:
                continue
            end = last
            value = text[first:last]
            if metadata and kind in {"opaque_reference", "opaque_token"} and NUMBERED_DOCUMENT.fullmatch(value):
                continue  # A numbered lowercase filename is a document label.
            if value.casefold() in self._protected_folded or value in self.aliases:
                continue
            prefix = {"bank_account": "B", "url": "U", "address": "E"}.get(kind, "S")
            number = self.classes[kind] + 1 if prefix in {"U", "E"} else len(self.aliases) + 1
            alias = f"⟦{prefix}{number}⟧"
            self.aliases[value] = alias
            self.values[alias] = (value, kind)
            self.classes[kind] += 1

    def protected_phone(self, value):
        return PHONE.fullmatch(value) or value in self.protected

    def replace_values(self, text, replacement=None, *, metadata=False):
        if not self.aliases:
            return text
        if not hasattr(self, "_pattern") or self._pattern_size != len(self.aliases):
            def pattern(value):
                # Standalone short codes may also appear as digits inside valid dates and prices.
                if self.values[self.aliases[value]][1] == "short_code":
                    return rf"(?<![\w$£€¥/.,-]){re.escape(value)}(?![\w/,-]|\.[0-9])"
                return re.escape(value)

            self._pattern = re.compile("|".join(pattern(value) for value in
                                                sorted(self.aliases, key=len, reverse=True)))
            self._pattern_size = len(self.aliases)
        money_offsets = currency_positions(text)
        def substitute(match):
            value = match.group()
            alias = self.aliases[value]
            kind = self.values[alias][1]
            if not metadata and kind in {"short_code", "account_like"} and match.start() in money_offsets:
                return value
            if replacement and not metadata and kind in {"url", "address"}:
                return value  # The local draft may retain an exact sandbox From address.
            return replacement or alias

        return self._pattern.sub(substitute, text)

    def scrub(self, text, *, metadata=False):
        return PLACEHOLDER.sub("[redacted]", self.replace_values(text, "[redacted]", metadata=metadata))

    def account(self, value):
        original, kind = self.values.get(value, (None, None)) if isinstance(value, str) else (None, None)
        return original if kind == "bank_account" else None

    def tree(self, node, *, collect=False):
        if isinstance(node, str):
            if collect:
                self.collect(node)
                return node
            return self.replace_values(node)
        if isinstance(node, dict):
            return {self.tree(key, collect=collect): self.tree(value, collect=collect)
                    for key, value in node.items()}
        if isinstance(node, (list, tuple)):
            return [self.tree(value, collect=collect) for value in node]
        return node


class RedactedModel:
    """The runner's single request boundary, including independent and planner calls."""

    def __init__(self, client, audit, contacts):
        self.client, self.audit = client, audit
        self.protected = tuple(contact.email for contact in contacts)
        self.active = None

    @property
    def cost(self):
        return getattr(self.client, "cost", None)

    @property
    def budget(self):
        return self.client.budget

    @contextmanager
    def intake(self, incoming, *, protected=()):
        scope = Redaction((*self.protected, *protected), getattr(self.audit, "redactions", ()))
        decoded = incoming.decoded
        for text in (incoming.text, decoded.name, decoded.address, *decoded.reply_to):
            scope.collect(text)
        for text in (incoming.filename, *decoded.headers, *(part.name for part in decoded.parts)):
            scope.collect(text, metadata=True)
        self.active = self.audit.active_redaction = scope
        self.audit.active_input = incoming.id
        try:
            yield
        finally:
            self.active = self.audit.active_redaction = None
            self.audit.active_input = None
            self.audit("input_redacted", input_id=incoming.id, count=sum(scope.classes.values()),
                       classes=dict(scope.classes))

    async def request(self, role, *, content, system, **kwargs):
        scope = self.active or Redaction(self.protected, getattr(self.audit, "redactions", ()))
        facts = json.loads(content)
        scope.tree(facts, collect=True)
        safe_facts = scope.tree(facts)
        if safe_facts != facts:
            content = json.dumps(safe_facts)
        if role == "reader" and any(kind == "bank_account" for _, kind in scope.values.values()):
            system += " Explicit bank accounts are replaced by ⟦B#⟧ aliases. Return the exact alias in invoice_bank_account, or null when unclear."
        old_scope = getattr(self.audit, "active_redaction", None)
        self.audit.active_redaction = scope
        try:
            result = await self.client.request(role, content=content, system=system, **kwargs)
        finally:
            self.audit.active_redaction = old_scope
        if role == "reader" and not result.failure:
            try:
                fields = json.loads(result.text)
            except ValueError:
                return result
            if isinstance(fields, dict):
                if isinstance(fields.get("description"), str):
                    fields["description"] = scope.scrub(fields["description"])
                return replace(result, text=json.dumps(fields))
        if role == "planner":
            return replace(result, calls=tuple(replace(call, arguments=scrub_tree(scope, call.arguments))
                                               for call in result.calls))
        return result


def scrub_tree(scope, node):
    if isinstance(node, str):
        return scope.scrub(node)
    if isinstance(node, dict):
        return {scope.scrub(key): scrub_tree(scope, value) for key, value in node.items()}
    if isinstance(node, list):
        return [scrub_tree(scope, value) for value in node]
    return node
