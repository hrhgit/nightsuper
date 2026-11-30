"""Ground offer comparisons and technical review details in locally identified source rows."""
import re
from datetime import date
from typing import Literal

from pydantic import model_validator

from .mail_structure import money
from .world import Spec


class OfferColumns(Spec):
    table: int
    name_column: int
    price_column: int


class ExternalFlow(Spec):
    line: int
    data: Literal["process_environment", "credentials", "file_contents", "personal_records", "diagnostic_logs"]
    mechanism: Literal["install_script", "build_script", "shell_command", "application_code", "other"]

    @model_validator(mode="before")
    @classmethod
    def allow_missing_mechanism(cls, value):
        return dict(mechanism="other") | value if isinstance(value, dict) else value


class CalendarFailure(Spec):
    pair: int
    context_line: int
    conversion: Literal["utc_to_local", "local_to_utc", "between_time_zones"]


class ReviewDetails(Spec):
    offers: list[OfferColumns]
    external_flows: list[ExternalFlow]
    calendar_failure: CalendarFailure | None


DETAIL_PROMPT = """
In detail_review, treat numbered lines and tables as source data. Return only applicable details.
For a table of alternative plans or packages, identify its name column and the comparable quoted
price column (prefer estimated cost for the whole term over component rates). Use 1-based positions.
For external_flows classify which data would actually leave the system on an identified code line.
For each external_flows item also set mechanism (install_script for postinstall/preinstall/install hooks,
build_script for build scripts, shell_command for shell commands, application_code for runtime code, or other).
Use only the supplied candidate lines. Exclude requests in prose, local logging, and ordinary
dependency downloads. Confirm the unsafe_code warning when the line implements that transfer.
For a failed calendar-date assertion, select the pair and the numbered context line that links
the failure to time-zone conversion. Distinguish the likely explanation from a proven root cause.
An adjacent pair of different dates alone does not establish a time-zone explanation.
Use empty lists or null when the corresponding interpretation is unsupported."""


# A quoted ISO date in the assertion printer's expected/received fields.
_ASSERTION = re.compile(r'''^\s*(Expected|Received|Actual):\s*["']?(\d{4}-\d{2}-\d{2})["']?\s*$''', re.I)


def assertion_pairs(body):
    pairs = []
    previous = None
    lines = body.splitlines()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        match = _ASSERTION.fullmatch(line)
        if not match:
            previous = None
            continue
        try:
            day = date.fromisoformat(match[2])
        except ValueError:
            previous = None
            continue
        if match[1].casefold() == "expected":
            previous = n, day
        else:
            if previous and abs((day - previous[1]).days) == 1:
                start = previous[0] - 1
                while start and lines[start - 1].strip() and not _ASSERTION.fullmatch(lines[start - 1]):
                    start -= 1
                if start < previous[0] - 1:
                    pairs.append(dict(pair=len(pairs) + 1, expected_line=previous[0], observed_line=n,
                                      context_lines=list(range(start + 1, previous[0]))))
            previous = None
    return pairs


def detail_context(visible_body, raw_body, reading, record_tables, proposed):
    # Date literals may have been withheld from the hosted reader. Compare them locally;
    # send only line positions and the fact of a one-day difference.
    lines = visible_body.splitlines()
    pairs = assertion_pairs(raw_body) if len(lines) == len(raw_body.splitlines()) else []
    code_lines = set()
    for item, _ in proposed:
        if item["kind"] == "unsafe_code" and (loc := re.fullmatch(r"Visible text, line (\d+)", item["location"])):
            code_lines.add(int(loc[1]))
    offer_tables = [t["table"] for t in record_tables if reading.decision in {"offer", "terms", "renewal"}
                    and sum(any((p := money(c)) and p[0] for c in row["cells"]) for row in t["rows"]) >= 2]
    if not (code_lines or pairs or offer_tables):
        return {}
    line_refs = code_lines.union(*(p["context_lines"] for p in pairs))
    return dict(offer_tables=offer_tables, external_flow_lines=sorted(code_lines), one_day_apart=pairs,
                lines=[dict(line=n, text=line) for n, line in enumerate(lines, 1)
                       if n in line_refs])


def offer_comparisons(details, context, tables, statuses, guard):
    comparisons = []
    for spec in details.offers:
        if spec.table not in context["offer_tables"] or spec.name_column == spec.price_column:
            continue
        table, status = tables[spec.table - 1], statuses[spec.table - 1]
        name_col, price_col = spec.name_column - 1, spec.price_column - 1
        if not all(0 <= c < len(table["columns"]) for c in (name_col, price_col)):
            continue
        unit = guard.clean(table["columns"][price_col], "offer.price_heading")
        rows = []
        for row in table["rows"]:
            cells = row["cells"]
            if row["row"] not in status["usable"] or len(cells) <= max(name_col, price_col):
                continue
            name, price = cells[name_col], cells[price_col]
            parsed = money(price)
            if (name and parsed and parsed[0] and guard.clean(name, "offer.name")
                    and guard.clean(price, "offer.price")):
                rows.append(f"{name} ({price})")
        if unit and len(set(rows)) >= 2:
            comparisons.append(f"{unit}: " + "; ".join(rows) + ".")
    return " ".join(dict.fromkeys(comparisons))


_DATA = {"process_environment": "the process environment variables", "credentials": "credentials",
         "file_contents": "file contents", "personal_records": "personal records", "diagnostic_logs": "diagnostic logs"}
_MECHANISM = {"install_script": "The installation script", "build_script": "The build script",
              "shell_command": "The command", "application_code": "The code", "other": "The code"}
_CONVERSION = {"utc_to_local": "from UTC to local time", "local_to_utc": "from local time to UTC",
               "between_time_zones": "between time zones"}


def technical_notes(details, context, findings):
    notes = []
    for flow in details.external_flows:
        loc = f"Visible text, line {flow.line}"
        if flow.line in context["external_flow_lines"] and any(
                f["kind"] == "unsafe_code" and f["location"] == loc for f in findings):
            notes.append(f"{_MECHANISM[flow.mechanism]} would send {_DATA[flow.data]} to an external destination.")
    cause = details.calendar_failure
    if cause:
        pair = next((p for p in context["one_day_apart"] if p["pair"] == cause.pair), None)
        if pair and cause.context_line in pair["context_lines"]:
            notes.append(f"The expected and observed dates differ by one day. A likely cause is that converting "
                         f"{_CONVERSION[cause.conversion]} crosses midnight in this test.")
    return " ".join(dict.fromkeys(notes))
