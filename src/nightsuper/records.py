"""Parse record locations locally and check the document rules identified by the reader."""
import csv
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from io import StringIO
from itertools import islice
from statistics import quantiles
from typing import Literal

from pydantic import FiniteFloat, model_validator

from .mail_structure import cell_type, finding, money, temporal_value, time_display
from .redaction import CURRENCY_MARK
from .world import Spec


class ColumnRule(Spec):
    column: int
    meaning: Literal["record_id", "series_id", "observation_time", "measurement", "percentage_0_to_100",
                     "past_year", "unit_price", "quantity", "line_amount", "other"]

    @model_validator(mode="before")
    @classmethod
    def restore_meaning(cls, data):
        if not isinstance(data, dict):
            return data
        legacy = {"relative_humidity_percent": "percentage_0_to_100", "published_year": "past_year"}
        updated = {"meaning": "other"} | data
        if updated.get("meaning") in legacy:
            updated["meaning"] = legacy[updated["meaning"]]
        return updated

    value_type: Literal["text", "number", "date", "time", "date and time", "unknown"]
    identifiers: Literal["unique", "repeat", "unspecified"]
    unit: str
    unit_column: int | None
    minimum: FiniteFloat | None
    maximum: FiniteFloat | None
    evidence: str


class SumRule(Spec):
    row: int
    column: int
    addend_rows: list[int]


class ClosingTotal(Spec):
    table: int
    row: int
    column: int
    label_column: int
    evidence: str


class TableRules(Spec):
    table: int
    columns: list[ColumnRule]
    sums: list[SumRule]


@dataclass
class RecordTable:
    name: str
    columns: list[str]
    rows: dict[int, list]
    source: str
    path: str = ""
    dropped: dict[int, str] = field(default_factory=dict)

    def where(self, row, column=None):
        label = self.columns[column] if column is not None else None
        if self.path:
            return f"{self.name}, {self.path}[{row - 1}]" + (f".{label}" if label else "")
        return f"{self.name}, row {row}" + (f", column {label}" if label else "")

    @staticmethod
    def visible_cell(value, sanitize):
        return sanitize(str(value)) if isinstance(value, (str, int, float, bool)) else None

    def for_reader(self, table, sanitize):
        # Number each row using its original position. Shorten nothing in the input.
        return dict(table=table, columns=[sanitize(label) for label in self.columns],
                    rows=[dict(row=index, cells=[self.visible_cell(value, sanitize) for value in row])
                          for index, row in self.rows.items()],
                    dropped=sorted(self.dropped))


def parse_delimited(part):
    lines = StringIO(part.text, newline="").readlines()
    delimiter = "\t" if part.format == ".tsv" else ","
    offset = 0
    reader = csv.reader(lines, strict=True, delimiter=delimiter)
    table = RecordTable(part.name, [], {}, part.text)
    preamble, findings = [], []
    while True:
        index = offset + reader.line_num + 1
        try:
            row = next(reader, None)
        except csv.Error:
            findings.append(finding("malformed_row", f"{part.name}, row {index}, column unknown",
                                    "A field could not be parsed because its quoting or structure is invalid."))
            table.dropped[index] = findings[-1]["detail"]
            if offset + reader.line_num > index:
                # An unclosed quote can consume the rest of the export. Restart
                # after that physical line and keep only complete later records.
                offset = index
                reader = csv.reader(islice(lines, offset, None), strict=True, delimiter=delimiter)
            continue
        if row is None:
            break
        if not row:
            continue
        if not table.columns:
            if len(row) == 1:
                preamble.append((index, row))
            else:
                table.columns = row
            continue
        if len(row) != len(table.columns):
            label = table.columns[len(row)] if len(row) < len(table.columns) else f"#{len(table.columns) + 1}"
            findings.append(finding("malformed_row", f"{table.where(index)}, column {label}",
                                    f"Expected {len(table.columns)} columns and found {len(row)}."))
            table.dropped[index] = findings[-1]["detail"]
        table.rows[index] = row
    if not table.columns and preamble:
        _, table.columns = preamble[0]
        table.rows = dict(preamble[1:])
    return [table] if table.columns or table.dropped else [], findings


def record_arrays(value, path="$"):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from record_arrays(child, f"{path}.{key}")
    if isinstance(value, list):
        if any(isinstance(item, dict) for item in value):
            yield path, value
        for index, child in enumerate(value):
            yield from record_arrays(child, f"{path}[{index}]")


JSON_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|[\[\]{},:]')
JSON_FIELD = re.compile(r'("(?:\\.|[^"\\])*")\s*:\s*$')
DROPPED = object()


def salvage_array(text, start):
    """Only recover whole entries separated by commas at the array's own depth."""
    depth, first = 0, start
    for token in JSON_TOKEN.finditer(text, start):
        value = token.group()
        if not depth and value in {",", "]"}:
            try:
                yield json.loads(text[first:token.start()])
            except (ValueError, RecursionError):
                yield DROPPED
            first = token.end()
            if value == "]":
                return
        elif value in {"{", "["}:
            depth += 1
        elif value in {"}", "]"}:
            depth -= 1
    trailing = text[first:].strip()
    if trailing:
        try:
            yield json.loads(trailing)
        except (ValueError, RecursionError):
            yield DROPPED


def salvage_records(text):
    tokens = JSON_TOKEN.finditer(text)
    first = next(tokens, None)
    if first is None:
        return
    if first.group() == "[" and not text[:first.start()].strip():
        yield "$", list(salvage_array(text, first.end()))
        return
    if first.group() != "{" or text[:first.start()].strip():
        return
    depth = 1
    for token in tokens:
        value = token.group()
        if depth == 1 and value == "[" and (key := JSON_FIELD.search(text[:token.start()])):
            try:
                label = json.loads(key[1])
            except json.JSONDecodeError:
                pass
            else:
                yield f"$.{label}", list(salvage_array(text, token.end()))
        if value in {"[", "{"}:
            depth += 1
        elif value in {"]", "}"}:
            depth -= 1


def parse_json(part):
    findings = []
    try:
        arrays = list(record_arrays(json.loads(part.text)))
    except json.JSONDecodeError as error:
        findings.append(finding("malformed_document", f"{part.name}, line {error.lineno}, column {error.colno}",
                                f"JSON could not be parsed. {error.msg}."))
        arrays = list(salvage_records(part.text))
    except (RecursionError, ValueError):
        return [], [finding("malformed_document", f"{part.name}, JSON root", "JSON exceeds parser limits.")]
    tables = []
    for path, records in arrays:
        columns = list(dict.fromkeys(key for item in records if isinstance(item, dict) for key in item))
        if not columns:
            continue
        table = RecordTable(part.name, columns, {}, part.text, path)
        tables.append(table)
        for index, item in enumerate(records, 1):
            if isinstance(item, dict):
                table.rows[index] = [item.get(key) for key in columns]
            else:
                detail = ("An incomplete or invalid entry was dropped." if item is DROPPED else
                          "Expected an object alongside the other records.")
                table.dropped[index] = detail
                findings.append(finding("malformed_row", table.where(index), detail))
    return tables, findings


def parse_records(parts):
    tables, findings = [], []
    for part in parts:
        if part.format in {".csv", ".tsv", ".json"}:
            parsed, problems = (parse_json if part.format == ".json" else parse_delimited)(part)
            for number, table in enumerate(parsed, len(tables) + 1):
                for index in table.dropped:
                    location = table.where(index)
                    for item in problems:
                        if item["location"] == location or item["location"].startswith(location + ", column "):
                            item["record"] = dict(table=number, row=index)
            tables.extend(parsed)
            findings.extend(problems)
    return tables, findings


QUANTITY = re.compile(r"(.+?)\s*([%°][\w°/]*|[A-Za-zµ][A-Za-zµ0-9°/%·²³]*)")
BOUND = re.compile(r"(?<![\w.])[-+]?\d+(?:\.\d+)?")


def quantity(value):
    if parsed := money(value):
        unit, number = parsed
        return unit, number
    if match := QUANTITY.fullmatch(str(value).strip()):
        if parsed := money(match[1]):
            return match[2], parsed[1]
    return None


def normalize_unit(unit):
    # Standard equivalent currency symbols and ISO codes.
    return {"$": "usd", "€": "eur", "£": "gbp", "¥": "jpy"}.get(unit, unit.casefold())


def cites_column(table, rule, sanitize):
    index = rule.column - 1
    if not 0 <= index < len(table.columns):
        return False
    heading = sanitize(table.columns[index]).strip()
    citation = rule.evidence.strip()
    return citation == heading or bool(table.path and citation == json.dumps(heading, ensure_ascii=False))


SUMMARY_LABELS = frozenset({
    "total", "subtotal", "balance", "closing total", "closing balance", "grand total", "net total",
})


def summary_footer_cell(table, sanitize):
    """Detect an explicit summary/total footer in the final row of any record table."""
    if not table.rows:
        return None
    index = max(table.rows)
    row = table.rows[index]
    if len(row) != len(table.columns):
        return None
    label_cols = []
    amount_cols = []
    other_nonempty = False
    for col, raw in enumerate(row):
        text = table.visible_cell(raw, sanitize)
        cleaned = text.strip() if text else ""
        if not cleaned:
            continue
        if cleaned.casefold() in SUMMARY_LABELS:
            label_cols.append(col)
        elif (parsed := quantity(cleaned)) is not None:
            amount_cols.append((col, parsed))
        else:
            other_nonempty = True
    if len(label_cols) == 1 and len(amount_cols) == 1 and not other_nonempty and label_cols[0] != amount_cols[0][0]:
        col, parsed = amount_cols[0]
        return index, col, parsed
    return None


def check_layout(table, rules, totals, problem, year, sanitize, verified_sums):
    # Only unambiguous assignments anchored to their actual column heading.
    columns = defaultdict(set)
    for rule in rules.columns:
        index = rule.column - 1
        if rule.meaning != "other" and cites_column(table, rule, sanitize):
            columns[rule.meaning].add(index)
        elif rule.identifiers == "unique" and cites_column(table, rule, sanitize):
            columns["record_id"].add(index)
    roles = {name: next(iter(indices)) for name, indices in columns.items() if len(indices) == 1}
    if "record_id" not in roles and "observation_time" not in roles:
        exact_id = [i for i, name in enumerate(table.columns)
                    if name.strip().casefold() == "id" and roles.get("series_id") != i]
        if len(exact_id) == 1:
            roles["record_id"] = exact_id[0]
        elif not rules.columns:
            id_cols = [i for i, name in enumerate(table.columns)
                       if (norm := name.strip().casefold().replace(" ", "_")) == "id" or norm.endswith("_id")]
            if len(id_cols) == 1:
                roles["record_id"] = id_cols[0]
    if not roles:
        return
    keys, last, samples = {}, {}, defaultdict(list)
    measurement = roles.get("measurement")
    monetary_heading = measurement is not None and CURRENCY_MARK.search(
        table.columns[measurement].replace("_", " ").upper())
    unit_column = next((rule.unit_column for rule in rules.columns
                        if rule.meaning == "measurement" and rule.column - 1 == measurement
                        and cites_column(table, rule, sanitize) and rule.unit_column != rule.column
                        and rule.unit_column), None)
    for index, row in table.rows.items():
        if index in totals:
            continue

        def cell(role):
            col = roles.get(role)
            return row[col] if col is not None and col < len(row) else None

        for role in ("record_id", "series_id"):
            if role not in roles:
                continue
            key = cell(role)
            if key is None or not str(key).strip():
                problem(index, roles[role], "Required identifier is missing.")
            elif role == "record_id" and isinstance(key, (str, int)):
                key = str(key).strip()
                if key in keys:
                    first = keys[key]
                    problem(index, roles[role], f"Identifier also appears at {table.where(first)}.")
                    problem(first, roles[role], f"Identifier also appears at {table.where(index)}.")
                else:
                    keys[key] = index
        if index in table.dropped:
            continue
        past_year = cell("past_year")
        if past_year is not None and (not re.fullmatch(r"[0-9]{4}", str(past_year))
                                      or year is not None and int(past_year) > year):
            problem(index, roles["past_year"], "Expected a valid non-future 4-digit year.")
        pct = quantity(cell("percentage_0_to_100"))
        if pct and not 0 <= pct[1] <= 100:
            problem(index, roles["percentage_0_to_100"], "Percentage value is outside 0–100.")
        series = cell("series_id")
        if not isinstance(series, (str, int)):
            series = None
        stamp = cell("observation_time")
        has_series = "series_id" not in roles or series is not None and str(series).strip()
        if has_series and stamp and cell_type(stamp) == "date and time":
            try:
                instant = temporal_value(str(stamp).strip(), "date and time")
                if series in last and instant < last[series]:
                    problem(index, roles["observation_time"], "Timestamp precedes the previous observation in this series.")
                last[series] = instant
            except (TypeError, ValueError):
                pass  # No ordering claim for invalid or incompatible timestamps.
        measure = quantity(cell("measurement"))
        if has_series and measure:
            row_unit = row[unit_column - 1] if unit_column and 0 < unit_column <= len(row) else None
            unit = str(row_unit or measure[0]).strip()
            # A large transaction can be valid. Only apply the sensor outlier
            # check to non-monetary values, using the units printed in the file.
            monetary = CURRENCY_MARK.fullmatch(unit.upper()) if unit else monetary_heading
            if not monetary:
                samples[(series, unit)].append((index, measure[1]))
        if {"unit_price", "quantity", "line_amount"} <= roles.keys():
            parts = [money(sanitize(str(cell(role)))) for role in ("unit_price", "quantity", "line_amount")]
            if all(parts):
                (currency, price), (unit, count), (total_currency, stated) = parts
                if not unit and currency == total_currency:
                    computed = price * count
                    detail = f"{currency}{price} × {count} = {currency}{computed}"
                    if computed != stated:
                        problem(index, roles["line_amount"], f"{detail}; the line states {currency}{stated}.",
                                "total_mismatch")
                    else:
                        verified_sums.append(f"{table.where(index)}: {detail}.")
    for points in samples.values():
        if len(points) >= 4:
            lower, _, upper = quantiles([v for _, v in points], n=4, method="inclusive")
            fence = Decimal('1.5') * (upper - lower)
            for index, value in points:
                if value < lower - fence or value > upper + fence:
                    problem(index, roles["measurement"], "Unusual reading relative to this series and unit; verify before use.")


def closing_cells(table, candidates, sanitize):
    cells = {}
    for item in candidates:
        row = table.rows.get(item.row, [])
        if (item.column == item.label_column or not 1 <= item.column <= len(row)
                or not 1 <= item.label_column <= len(row) or not item.evidence.strip()):
            continue
        label = table.visible_cell(row[item.label_column - 1], sanitize)
        if label and label.strip() == item.evidence.strip():
            value = quantity(table.visible_cell(row[item.column - 1], sanitize))
            cells[item.row, item.column - 1] = value
    if footer := summary_footer_cell(table, sanitize):
        index, col, parsed = footer
        cells.setdefault((index, col), parsed)
    return cells


def check_records(table, rules, source, *, sanitize=lambda value: value, year=None, closing=()):
    bad = set(table.dropped)
    sum_blocking = set(table.dropped)
    column_bad = defaultdict(set)
    totals = {rule.row for rule in rules.sums if rule.row in table.rows}
    closing_values = closing_cells(table, closing, sanitize)
    totals.update(index for index, _ in closing_values)
    findings, uncertain, verified_sums, calculations = [], [], [], []
    reasons = defaultdict(list, {index: [detail] for index, detail in table.dropped.items()})

    def problem(index, column, detail, kind="invalid_value"):
        findings.append({**finding(kind, table.where(index, column), detail),
                         "record": dict(table=rules.table, row=index)})
        bad.add(index)
        column_bad[column].add(index)
        if "Duplicate identifier" in detail or "Identifier also appears" in detail:
            sum_blocking.add(index)
        reasons[index].append(f"{table.where(index, column)}. {detail}")

    textual = {rule.column - 1 for rule in rules.columns if rule.value_type == "text"}
    for rule in rules.columns:
        column = rule.column - 1
        if not 0 <= column < len(table.columns):
            uncertain.append("A proposed column is absent.")
            continue
        evidence = bool(rule.evidence.strip() and rule.evidence in source)
        limits = {Decimal(value) for value in BOUND.findall(rule.evidence)} if evidence else set()
        low, high = (Decimal(str(value)) if value is not None else None
                     for value in (rule.minimum, rule.maximum))
        if any(value is not None and value not in limits for value in (low, high)) or (
                low is not None and high is not None and low > high):
            uncertain.append(f"The stated range for {table.columns[column]} could not be confirmed.")
            low = high = None
        values = [(index, row[column]) for index, row in table.rows.items()
                  if index not in totals and len(row) > column and row[column] not in (None, "")]
        unit = rule.unit
        unit_column = rule.unit_column - 1 if rule.unit_column is not None else None
        if unit_column is not None and (unit_column == column or not 0 <= unit_column < len(table.columns)):
            uncertain.append(f"The unit column for {table.columns[column]} is absent or invalid.")
            unit_column = None
        if not re.fullmatch(r"[\w°%$€£¥/·²³]*", unit):
            uncertain.append(f"The expected unit for {table.columns[column]} could not be confirmed.")
            unit = ""
        def declared_unit(index):
            row = table.rows[index]
            if unit_column is not None and len(row) > unit_column and isinstance(row[unit_column], str):
                return row[unit_column].strip()
            return ""

        explicit_units = [provided for index, value in values
                          if (provided := declared_unit(index) or ((quantity(value) or ("",))[0]))]
        counts = Counter(normalize_unit(value) for value in explicit_units)
        # A model's description of a unit (or billing period) does not override
        # units actually printed in cells. Preserve explicit declarations in headings or prose.
        heading_text = table.columns[column].replace("_", " ")
        heading_has_unit = bool(unit and re.search(
            r"(?<![A-Za-z0-9])" + re.escape(unit) + r"(?![A-Za-z0-9])", heading_text, re.I))
        if counts and normalize_unit(unit) not in counts and unit and not heading_has_unit and not (
                evidence and rule.evidence.strip() != table.columns[column]
                and re.search(r"(?<!\w)" + re.escape(unit) + r"(?!\w)", rule.evidence, re.I)):
            unit = ""
        is_numeric = rule.value_type == "number" or (
            rule.meaning in {"measurement", "percentage_0_to_100"} and bool(unit) and rule.value_type == "unknown"
        )
        if not unit and len(counts) > 1 and is_numeric:
            common, count = counts.most_common(1)[0]
            if count > len(explicit_units) / 2:
                unit = next(value for value in explicit_units if normalize_unit(value) == common)
                uncertain.append(f"The reading gave no unit for {table.columns[column]}. Most rows use {unit}.")
            else:
                uncertain.append(f"Mixed units in {table.columns[column]}. The intended unit is unclear.")
                findings.append(finding("invalid_value", f"{table.name}, column {table.columns[column]}",
                                        "The column has different units without a clear expected unit."))
        seen = {}
        for index, value in values:
            text = str(value).strip()
            numeric = quantity(value)
            if is_numeric:
                if not numeric:
                    problem(index, column, f"Expected a number. Found {text!r}.")
                else:
                    actual_unit, number = numeric
                    label_unit = declared_unit(index)
                    reported = {value for value in (label_unit, actual_unit) if value}
                    for value in sorted(reported):
                        if unit and normalize_unit(unit) != normalize_unit(value):
                            problem(index, column, f"Expected {unit}. Found {value}.")
                    if len({normalize_unit(value) for value in reported}) > 1:
                        problem(index, column, f"The cell's {actual_unit} disagrees with the row's {label_unit}.")
                    if (low is not None and number < low) or (high is not None and number > high):
                        problem(index, column, f"{text} is outside the stated range ({low if low is not None else 'open'} to "
                                               f"{high if high is not None else 'open'}).")
            elif rule.value_type in {"date", "time", "date and time"} and cell_type(value) != rule.value_type:
                problem(index, column, f"Expected a {rule.value_type}. Found {text!r}.")
            if (rule.identifiers == "unique" and evidence
                    and not (rule.meaning == "record_id" and cites_column(table, rule, sanitize))):
                if text in seen:
                    problem(index, column, f"Duplicate identifier. First used at {table.where(seen[text], column)}.")
                    original = seen[text]
                    bad.add(original)
                    sum_blocking.add(original)
                    sum_blocking.add(index)
                    reasons[original].append(f"Duplicate identifier. Also used at {table.where(index, column)}.")
                else:
                    seen[text] = index

    check_layout(table, rules, totals, problem, year, sanitize, verified_sums)

    # Validate date shapes even when the reader supplies no semantic rules.
    for index, row in table.rows.items():
        for column, value in enumerate(row[:len(table.columns)]):
            actual = cell_type(value)
            if actual in {"date", "time", "date and time"}:
                text = str(value).strip()
                try:
                    temporal_value(text, actual)
                except (ValueError, AttributeError):
                    if column in textual:
                        uncertain.append(f"The reading treated {table.where(index, column)} as text, but it has an impossible date or time.")
                    problem(index, column, f"{time_display(text)!r} is an impossible {actual}.", "impossible_time")

    for rule in rules.sums:
        column, index = rule.column - 1, rule.row
        if not 0 <= column < len(table.columns) or index not in table.rows:
            uncertain.append("A proposed total location is absent.")
            continue
        rows = list(dict.fromkeys(rule.addend_rows))
        blocking = sum_blocking | column_bad[column]
        if (index, column) in closing_values:
            preceding = {i for i in table.rows if i < index and i not in totals}
            if any(i <= index for i in blocking) or set(rows) != preceding:
                continue  # A surviving subset cannot certify the closing total.
        location = table.where(index, column)
        chosen = [table.rows.get(row, []) for row in [index, *rows]]
        values = [quantity(table.visible_cell(row[column], sanitize)) if len(row) > column else None
                  for row in chosen]
        units = {normalize_unit(value[0]): value[0] for value in values if value and value[0]}
        if (not rows or index in rows or len(rule.addend_rows) != len(rows)
                or any(row >= index for row in rows) or len(units) > 1 or not all(values)):
            uncertain.append(f"Could not verify the sum at {location} against rows {', '.join(map(str, rows)) or 'unspecified'}.")
            continue
        if blocking.intersection(rows):
            uncertain.append(f"The sum at {location} includes defective rows; verify the original transactions before using the total.")
            continue
        unit = next(iter(units.values()), "")
        stated, *parts = [amount[1] for amount in values]
        computed = sum(parts)
        prefix = unit if unit in "$£€¥" else ""
        suffix = f" {unit}" if unit and not prefix else ""
        calculation = (f"Stated {prefix}{stated}{suffix}. Rows {', '.join(map(str, rows))} add to "
                       f"{prefix}{computed}{suffix}.")
        if stated != computed:
            calculations.append(dict(stated=str(stated), computed=str(computed), currency=unit, location=location))
            problem(index, column, f"{calculation} Difference {prefix}{abs(stated - computed)}{suffix}.",
                    "total_mismatch")
        elif bad.intersection(rows):
            uncertain.append(f"The sum at {location} matches the raw figures, but includes rows with other defects; verify before use.")
        else:
            calculations.append(dict(stated=str(stated), computed=str(computed), currency=unit, location=location))
            verified_sums.append(calculation)

    usable = sorted(set(table.rows) - bad - totals)
    unverified = []
    for (index, col), parsed in closing_values.items():
        location = table.where(index, col)
        if any(c["location"] == location for c in calculations):
            continue
        independently_located = any(rule.row == index and rule.column == col + 1 for rule in rules.sums)
        if not independently_located:
            bad.add(index)
            reasons[index].append("Check whether this labelled row is a closing total or a transaction.")
        if parsed is None:
            unverified.append(f"The labelled closing total at {location} has no readable amount. Verify the statement.")
            continue
        unit, stated = parsed
        note = f"The statement gives {unit}{stated} at {location}. Its closing total is unverified." if independently_located else (
            f"The possible closing total of {unit}{stated} at {location} is unverified.")
        preceding = [i for i in usable if i < index]
        amounts = [quantity(table.visible_cell(table.rows[i][col], sanitize)) if len(table.rows[i]) > col
                   else None for i in preceding]
        if amounts and all(value and normalize_unit(value[0]) == normalize_unit(unit) for value in amounts):
            subtotal = sum(value[1] for value in amounts)
            note += f" Usable rows {', '.join(map(str, preceding))} alone sum to {unit}{subtotal}."
        unverified.append(note)
    defective = [dict(row=index, location=table.where(index), reasons=list(dict.fromkeys(reasons[index])))
                 for index in sorted(bad)]
    return findings, dict(table=table.name + (f", {table.path}" if table.path else ""),
                          usable=usable, dropped=sorted(bad), usable_rows=usable, defective_rows=defective,
                          uncertainty=list(dict.fromkeys(uncertain)), verified_sums=verified_sums,
                          calculations=calculations, **({"unverified_closings": unverified} if unverified else {}))



def enforce_record_partition(tables, statuses, findings):
    """A source-located defect belongs to that table and that row only."""
    for number, (table, status) in enumerate(zip(tables, statuses, strict=True), 1):
        status["table_id"] = number
        defects = {item["row"]: item for item in status["defective_rows"]}
        for issue in findings:
            record = issue.get("record")
            if not record or record["table"] != number:
                continue
            index = record["row"]
            row = defects.setdefault(index, dict(row=index, location=table.where(index), reasons=[]))
            reason = f"{issue['location']}. {issue['detail']}"
            if issue["detail"] not in row["reasons"] and reason not in row["reasons"]:
                row["reasons"].append(reason)
        usable = sorted(set(status["usable_rows"]) - defects.keys())
        status.update(usable=usable, usable_rows=usable, dropped=sorted(defects),
                      defective_rows=[defects[index] for index in sorted(defects)])
