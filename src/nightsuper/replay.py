"""Recorded model exchanges and a strict comparison of replayed effects."""
import asyncio
from collections import deque
from itertools import zip_longest
import json
from pathlib import Path
import re

from pydantic import ValidationError

from .availability import AvailabilityReading, VendorAvailabilityReading
from .budget import BudgetLedger, ModelError, ModelUnavailable
from .confirmation import Confirmation
from .control import serve_run
from .filed_mail import ROLE as FILED_ROLE
from .filed_mail import (ArtifactCheck, CopyGuard, DetailedEvidenceCheck, EvidenceCheck, evidence_source, instruction_citations, pack_evidence,
                         reading_source, record_reading,
                         restore_reading, unpack_evidence)
from .llm import ModelResult, ToolCall
from .redaction import BANK_LINE
from .reader import account_fingerprint, hazard_hints, reading_issues, reading_schema
from .reader_checks import PaymentChangeScreen, SafetyScreen
from .writer import BodyCheck
from .hidden_review import HiddenReview, normalized
from .storage import restore_runtime


EFFECTS = {
    "planner_proposal", "policy_verdict", "release_denied", "outbox_queued", "outbox_sent",
    "outbox_held", "outbox_voided", "tool_result", "state_changed", "owner_action_required",
    "human_touches", "safety_screen", "invoice_held", "tenant_slot_reply", "tenant_windows_unconfirmed",
    "duplicate_linked", "duplicate_separated", "run_finished", "workflow_step",
    "engine_policy_mismatch", "STOP", "RESUME",
}


STRUCTURED_CHECKS = {
    "payment_change_screen": PaymentChangeScreen,
    "slot_confirmation": Confirmation,
    "tenant_windows": AvailabilityReading,
    "vendor_windows": VendorAvailabilityReading,
    "body_check": BodyCheck,
}


def record_response(record, role, result, content):
    row = {"role": role, "failure": result.failure}
    if role == "reader" and not result.failure:
        try:
            reading = reading_schema(json.loads(content).get("sender_role")).model_validate_json(result.text, strict=True)
        except ValueError as error:
            row.update(invalid_reading=True, issues=reading_issues(error))
            if hints := hazard_hints(result.text):
                row["hazard_flags"] = hints
        else:
            fields = reading.model_dump(mode="json", exclude={"invoice_bank_account", "description"})
            fields["description"] = record.safe_text(reading.description)
            scope = getattr(record, "active_redaction", None)
            value = (scope.account(reading.invoice_bank_account) if scope else None) or reading.invoice_bank_account
            row.update(reading=fields, account_hash=account_fingerprint(value)[0])
    if role == "safety_screen" and not result.failure:
        try:
            screen = SafetyScreen.model_validate_json(result.text)
        except ValueError:
            row["invalid_reading"] = True
        else:
            offset = json.loads(content)["input"].find(screen.evidence)
            row["screen"] = dict(kind=screen.kind, life_safety_now=screen.life_safety_now,
                                 offset=offset, length=len(screen.evidence))
    if role in STRUCTURED_CHECKS and not result.failure:
        try:
            parsed = STRUCTURED_CHECKS[role].model_validate_json(result.text)
        except ValidationError:
            row["invalid_reading"] = True
        else:
            row["check"] = parsed.model_dump(mode="json")
    if role == FILED_ROLE and not result.failure:
        try:
            facts = json.loads(content)
            if "candidates" in facts:
                source = evidence_source(facts)
                schema = DetailedEvidenceCheck if "detail_review" in facts else EvidenceCheck
                checked = (ArtifactCheck.model_validate_json(result.text) if "numbered_lines" in facts else
                           instruction_citations(schema.model_validate_json(result.text), reading_source(facts)))
                fields = checked.model_dump()
                row["filed_evidence_check"] = pack_evidence(fields, source, CopyGuard(source, safe_text=record.safe_text))
            else:
                row["filed_reading"] = record_reading(result.text, facts, record.safe_text)
        except ValidationError as error:
            row["invalid_reading"] = True
            # Field paths and error types only, so a rejected reading can be diagnosed.
            row["issues"] = [dict(loc=".".join(str(part)[:40] for part in item["loc"]), type=item["type"])
                             for item in error.errors()[:10]]
    if role == "hidden_review" and not result.failure:
        try:
            review = HiddenReview.model_validate_json(result.text)
            texts = {item["id"]: item["text"] for item in json.loads(content)["passages"]}
        except (ValidationError, ValueError, KeyError, TypeError):
            row["invalid_reading"] = True
        else:
            # Record whether the evidence was verbatim, not the hidden text itself.
            row["hidden_review"] = [dict(id=item.id, directs=item.directs_automated_reader,
                                         verbatim=bool(item.evidence.strip()) and normalized(item.evidence)
                                         in normalized(texts.get(item.id, ""))) for item in review.passages]
    if role == "planner":
        row["calls"] = [{"name": record.safe_text(call.name),
                         "arguments": record.safe_data(call.arguments)} for call in result.calls]
    if role == "writer" and not result.failure:
        try:
            draft = json.loads(result.text)
            safe_text = getattr(record, "safe_text", lambda value: value)
            row["writer"] = {"body": safe_text(draft["body"])}
        except (ValueError, KeyError, TypeError):
            row["invalid_reading"] = True
    record("model_response", **row)


class ReplayMismatch(ValueError):
    pass


class RecordedCancellation(asyncio.CancelledError):
    def __init__(self, work_order, resumed):
        self.work_order = work_order
        self.resumed = resumed


async def replay_run(runner):
    while True:
        try:
            return await serve_run(runner)
        except RecordedCancellation as error:
            runner.stop(error.work_order, [], 0)
            if not error.resumed:
                return "stopped"
            runner.audit("run_finished", status="stopped")
            runner.dirty.clear()
            runner.resume(restore_runtime(runner.db))


class Tape:
    def __init__(self, path: Path):
        self.rows = [json.loads(line) for line in path.read_text().splitlines()]
        if not self.rows or self.rows[0].get("step") != "run_started":
            raise ReplayMismatch("The trace does not start with a run record.")
        self.start = self.rows[0]
        if (not re.fullmatch(r"[a-f0-9]{12}", self.start["run_id"])
                or "hold_seconds" not in self.start
                or self.rows[-1].get("step") != "run_finished"):
            raise ReplayMismatch("This trace lacks the settings or final record required for replay.")
        if self.start.get("workflow_version") not in {1, 2}:
            raise ReplayMismatch("This recording predates the current replay format.")
        if self.start.get("hidden_screen_version") or self.start.get("passage_review_version"):
            raise ReplayMismatch("This recording used the removed local passage reader.")
        self.responses = deque()
        cancelled = None
        for row in self.rows:
            if row["step"] == "model_response":
                response = dict(row)
                self.responses.append(response)
                if response.get("cancelled"):
                    cancelled = response
            elif cancelled is not None and row["step"] == "STOP":
                cancelled["stopped"] = True
            elif cancelled is not None and row["step"] == "RESUME":
                cancelled["resumed"] = True
                cancelled = None
        if len(self.responses) != sum(row["step"] == "model_request" for row in self.rows):
            raise ReplayMismatch("The trace does not have one recorded response per model request.")
        self.keys = deque(row["idempotency_key"] for row in self.rows if row["step"] == "outbox_queued")

    def key(self):
        if not self.keys:
            raise ReplayMismatch("Replay queued more items than the original run.")
        key = self.keys.popleft()
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            raise ReplayMismatch("Invalid recorded outbox identifier.")
        return key


class RecordedClient:
    def __init__(self, tape, audit, limits):
        self.tape, self.record = tape, audit
        self.calls = 0
        self.budget = BudgetLedger(limits.run_budget_usd, limits.order_budget_usd)
        self.cost = self.budget.total

    async def request(self, role, *, content, **kwargs):
        while True:
            if not self.tape.responses or self.tape.responses[0]["role"] != role:
                raise ReplayMismatch(f"Model call {self.calls + 1} expected a different role.")
            row = self.tape.responses.popleft()
            self.calls += 1
            self.record("model_request", role=role, provider="recorded")
            if not row.get("retrying"):
                break
        if row.get("cancelled"):
            if not row.get("stopped"):
                raise ReplayMismatch("The cancelled request has no corresponding stop.")
            self.record("model_response", role=role, failure="cancelled", cancelled=True)
            raise RecordedCancellation(getattr(self.record, "active_order", None), row.get("resumed", False))
        if row.get("model_error"):
            raise (ModelUnavailable if row.get("unavailable") else ModelError)(row["model_error"])
        if row["failure"]:
            return ModelResult(failure=row["failure"])
        if role == "planner":
            return ModelResult(calls=tuple(ToolCall(**call) for call in row["calls"]))
        if role == "writer":
            return ModelResult(text=json.dumps(row["writer"]))
        if row.get("invalid_reading"):
            fields = {"hazard_flags": row["hazard_flags"]} if "hazard_flags" in row else {}
            return ModelResult(text=json.dumps(fields))
        if role == "safety_screen":
            fields = dict(row["screen"])
            offset, length = fields.pop("offset"), fields.pop("length")
            if offset == -1:
                fields["evidence"] = json.loads(content)["input"] + "\n"
                return ModelResult(text=json.dumps(fields))
            fields["evidence"] = json.loads(content)["input"][offset:offset + length]
            return ModelResult(text=json.dumps(fields))
        if role in STRUCTURED_CHECKS:
            return ModelResult(text=json.dumps(row["check"]))
        if role == "hidden_review":
            texts = {item["id"]: item["text"] for item in json.loads(content)["passages"]}
            return ModelResult(text=json.dumps(dict(passages=[
                dict(id=item["id"], directs_automated_reader=item["directs"],
                     evidence=texts.get(item["id"], "") if item["verbatim"] else "")
                for item in row["hidden_review"]])))
        if role == FILED_ROLE:
            facts = json.loads(content)
            verifying = "candidates" in facts
            if verifying != ("filed_evidence_check" in row):
                raise ReplayMismatch(f"Model call {self.calls} expected a different filed-mail step.")
            if verifying:
                fields = unpack_evidence(row["filed_evidence_check"], evidence_source(facts))
                return ModelResult(text=json.dumps(fields))
            return ModelResult(text=json.dumps(restore_reading(row["filed_reading"], facts)))
        fields = dict(row["reading"], invoice_bank_account=None)
        if row.get("account_hash"):
            scope = getattr(self.record, "active_redaction", None)
            candidates = BANK_LINE.findall(json.loads(content)["input"])
            if scope:
                candidates.extend(alias for alias in scope.values if scope.account(alias))
            fields["invoice_bank_account"] = next(
                (value for value in candidates
                 if account_fingerprint((scope.account(value) if scope else None) or value)[0] == row["account_hash"]),
                "0",  # A recorded account that matches no invoice evidence remains unverified.
            )
        return ModelResult(text=json.dumps(fields))


def effects(records, *, digest_and_body=False):
    payments = {}
    for record in records:
        if record["step"] == "triage" and record.get("disposition") == "filed" and digest_and_body:
            yield {key: record[key] for key in ("step", "input_id", "digest_sha256") if key in record}
            continue
        if record["step"] == "model_response" and record.get("cancelled"):
            yield {key: record[key] for key in ("step", "role", "cancelled", "sim_time", "work_order") if key in record}
            continue
        if record["step"] not in EFFECTS:
            continue
        row = {key: value for key, value in record.items()
               if key not in {"wall_time", "elapsed_seconds", "run_id", "note"}}
        if row["step"] == "STOP":
            row.pop("cancel_ms", None)
            row.pop("cancelled", None)
        if row["step"] == "run_finished":
            row.pop("model_calls", None)
            row.pop("cost_usd", None)
        result = row.get("result", {})
        if not digest_and_body and "body_sha256" in result:
            result = row["result"] = {key: value for key, value in result.items() if key != "body_sha256"}
        if row.get("action") == "create_pending_payment" and "id" in result:
            label = f"payment:{result['invoice_id']}"
            payments[result["id"]] = label
            row["result"] = dict(result, id=label)
        if "payment_id" in row:
            row["payment_id"] = payments.setdefault(row["payment_id"], f"payment:{row['work_order']}")
        yield row


def compare(expected, actual):
    matched = 0
    strict = bool(expected and expected[0].get("workflow_version") == 2)
    for before, after in zip_longest(effects(expected, digest_and_body=strict),
                                     effects(actual, digest_and_body=strict)):
        if before != after:
            return matched, (before, after)
        matched += 1
    return matched, None
