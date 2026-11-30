import asyncio
import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from email.policy import default
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

from caldav.lib.error import DAVError
from httpx import HTTPError
from pypdf.errors import PyPdfError

from .adapters.bank import BankAdapter
from .adapters.calendar import CalendarAdapter
from .adapters.mail import MailAdapter
from .availability import corroborate_windows, verified_vendor_offer
from .confirmation import confirms_reply, latest_request, linked_reply, message_id, request_slot
from .duplicates import candidates as duplicate_candidates, needs_details
from . import hidden_review
from .filed_mail import CopyGuard, build_digest
from .mail_structure import inspect as inspect_structure
from .intake import SUPPORTED, receive
from .llm import BudgetReached, ModelClient, ModelError
from .engine import Auto, Choose, Escalate, Wait, escalation, next_step, timer
from .facts import read_visit_calendar, resolve_facts, visit_calendar_queries
from .orders import EscalationReason, Orders, State, TERMINAL
from .outbox import SERVICE_TIMEOUTS, DeferredRelease, EffectAbsent, Outbound, Outbox, ReleaseUnconfirmed
from .actions import Proposal
from .planner import plan
from .policy import (disclose, evaluate, invoice_hold_reason, invoice_visit_hold_reason,
                     linked_report_recipient, mail_capacity_release, owner_mail_release, quiet_release,
                     system_mail_release, withdrawn_visit)
from .redaction import RedactedModel
from .reader import ReaderBudgetReached, ReaderFailure, Window, cents, read
from .reader_checks import PAYMENT_CHANGE_PROMPT, PaymentChangeScreen, check, screen_safety
from .writer import BODY_CHECK_PROMPT, BODY_PROMPT, BodyCheck, BodyDraft, validate_body
from .rules import (
    REFERENCE, duplicate_order, hazard_urgency, inconsistent_invoice_total, invoice_unit_mismatch,
    invoice_facts,
    matching_tenant_order, matching_vendor_order, urgency, winter_heat_loss,
)
from .simulation import deliver
from .storage import migrate_outbox, save_runtime
from .workflow import (confirmation_templates, contains, booking_withdrawn, message_key, outbounds, owned_event_uid,
                       tenant_availability, vendor_queries, visit_windows)
from .world import Property, Script, SimClock, read_yaml

GENERATED_DROP = re.compile(r"^[a-f0-9]{12}-")


class RunIncomplete(Exception):
    pass


class Runner:
    def __init__(self, *, db, clock: SimClock, script: Script, property_: Property,
                 mail: MailAdapter, calendar: CalendarAdapter, bank: BankAdapter,
                 model: ModelClient, audit, limits, hold_seconds: int, drop: Path, raw: Path,
                 hold_wall_seconds: float = 0, realtime: bool = False):
        self.db, self.clock, self.script, self.property = db, clock, script, property_
        self.mail, self.calendar, self.bank = mail, calendar, bank
        self.audit, self.limits, self.drop, self.raw = audit, limits, drop, raw
        self.model = model
        self.orders = Orders(db, audit)
        migrate_outbox(db)
        self.outbox = Outbox(db, hold_seconds, audit)
        self.safety_texts = read_yaml(Path("config/safety_texts.yml"))
        self.owner = next(contact for contact in property_.contacts if contact.role == "owner")
        self.dirty = {}
        self.seen_drop = set()
        self.seen_mail = set()
        self.budget_stop = False
        self.budget_orders = set()
        self.hold_wall_seconds = hold_wall_seconds
        self.resuming = False
        self.realtime = realtime
        with self.db:
            if "filename" not in {row["name"] for row in self.db.execute("PRAGMA table_info(inputs)")}:
                self.db.execute("ALTER TABLE inputs ADD COLUMN filename TEXT")
            self.db.executemany(
                "INSERT OR IGNORE INTO contacts VALUES (:id,:name,:email,:role,:unit,:trade,:bank_hash,:bank_last4)",
                [contact.model_dump() for contact in property_.contacts],
            )

    @property
    def model(self):
        return self._model.client

    @model.setter
    def model(self, client):
        self._model = RedactedModel(client, self.audit, self.property.contacts)

    async def run(self):
        try:
            return await self._run()
        except SERVICE_TIMEOUTS as error:
            self.audit("service_timeout", error=type(error).__name__)
            self.stop(None, [], 0)
            return "stopped"

    async def _run(self):
        self.drop.mkdir(parents=True, exist_ok=True)
        if self.resuming:
            await self._settle_releases()
            self._restore_notices()
            rows = self.db.execute("""
                SELECT * FROM inputs WHERE NOT processed AND extension IS NOT NULL
            """).fetchall()
            for row in rows:
                try:
                    await self._intake(Path(row["raw_path"]).read_bytes(), row["extension"],
                                       row["source"].split(":", 1)[0], retry_pending=True,
                                       filename=row["filename"])
                except BudgetReached as error:
                    self._stop_for_budget(error)
                    if self.budget_stop:
                        break
        while True:
            await asyncio.sleep(0)
            self.checkpoint()
            if not self.budget_stop:
                try:
                    await self._poll_world()
                except BudgetReached as error:
                    self._stop_for_budget(error)
                else:
                    for timer in self.orders.due_timers(self.clock.now):
                        self.dirty[timer["work_order"]] = None

            try:
                await self._release_due()
            except ReleaseUnconfirmed:
                self.stop(None, [], 0)
                return "stopped"

            if (not self.budget_stop and self.clock.next_due is not None
                    and self.clock.next_due <= self.clock.now):
                continue
            current, self.dirty = self.dirty, {}
            if not self.budget_stop:
                while current:
                    order_id = next(iter(current))
                    del current[order_id]
                    if order_id in self.budget_orders:
                        continue
                    try:
                        await self._plan_order(order_id)
                    except SERVICE_TIMEOUTS:
                        self.dirty.update({order_id: None, **current})
                        raise
                    except BudgetReached as error:
                        self._stop_for_budget(error)
                        if self.budget_stop:
                            break

            if self.dirty:
                continue
            outbox_due = self.outbox.next_due()
            if self.budget_stop and outbox_due is None:
                raise RunIncomplete("Run stopped under the model spending limit (R7).")
            timer_due = None if self.budget_stop else self.orders.next_timer()
            if self.hold_wall_seconds and outbox_due and outbox_due > self.clock.now and all(
                    due is None or outbox_due <= due for due in (timer_due, self.clock.next_due)):
                await asyncio.sleep(self.hold_wall_seconds)
            if self.realtime:
                if not self.budget_stop and not self.db.execute("SELECT 1 FROM work_orders WHERE state NOT IN ('CLOSED','ESCALATED')").fetchone():
                    self._queue_digest()
                await asyncio.sleep(0.5)
                continue
            if self.budget_stop:
                self.clock.now = max(self.clock.now, outbox_due)
                continue
            if not self.clock.jump(outbox_due, timer_due):
                if self._queue_digest():
                    continue
                break

        states = [row["state"] for row in self.db.execute("SELECT state FROM work_orders")]
        if (any(state not in {State.CLOSED, State.ESCALATED} for state in states)
                or self.db.execute("SELECT 1 FROM outbox WHERE status='failed'").fetchone()):
            raise RunIncomplete(f"Work did not finish successfully ({', '.join(states) or 'no work order'})")

    async def _release_due(self):
        async for item, result in self.outbox.release(lambda: self.clock.now, self._execute):
            if not item.work_order:
                continue
            order = self.orders.get(item.work_order)
            if self.budget_stop or item.work_order in self.budget_orders:
                if (item.action not in {"system_mail", "cancel_visit"} and order["state"] not in TERMINAL
                        and not self._has_queued_work(item.work_order)):
                    self._escalate(item.work_order, EscalationReason.BUDGET_EXHAUSTED, keep_notices=True)
                continue
            if result is None:
                if item.action != "system_mail" and order["state"] not in TERMINAL:
                    self._escalate(item.work_order, EscalationReason.TOOL_FAILED, f"Tool failed: {item.action}")
            elif item.action != "system_mail":
                self.dirty[item.work_order] = None

    def _release_blocked(self, order_id):
        return self.db.execute("""
            SELECT 1 FROM outbox WHERE work_order IS ? AND status='in_doubt'
        """, (order_id,)).fetchone() is not None

    async def _settle_releases(self):
        async for item, outcome in self.outbox.settle(self._execute):
            if outcome == "unavailable":
                self._quarantine_release(item.work_order)
            elif outcome == "absent" and item.action in {"system_mail", "cancel_visit"}:
                with self.db:
                    self.db.execute("INSERT OR IGNORE INTO paused_notices VALUES (?)", (item.id,))
            if item.work_order and outcome != "unavailable":
                self.dirty[item.work_order] = None

    def _quarantine_release(self, order_id):
        reason = EscalationReason.RELEASE_UNCONFIRMED
        with self.db:
            dropped = self.db.execute("""
                UPDATE outbox SET status='voided' WHERE work_order IS ? AND status='queued'
                RETURNING id
            """, (order_id,)).fetchall()
            self.db.execute("UPDATE timers SET fired=1 WHERE work_order=? AND NOT fired", (order_id,))
        for item in dropped:
            self.audit("outbox_voided", work_order=order_id, idempotency_key=item["id"])
        if order_id:
            previous = self.orders.get(order_id)["state"]
            if previous not in TERMINAL:
                self.orders.transition(order_id, State.ESCALATED)
            self.dirty.pop(order_id, None)
            self._refer_duplicate_reviews(order_id, reason)
        # This alert is local. No more outbound calls on the unresolved order.
        self.audit("owner_action_required", work_order=order_id, action="escalation",
                   reason_code=reason, note="Release could not be confirmed. Check the sandbox service.")

    def skip(self):
        if not self.realtime:
            return False
        jumped = self.clock.jump(self.orders.next_timer(), self.outbox.next_due())
        if jumped:
            self.checkpoint()
            self.audit("clock_skipped")
        return jumped

    def checkpoint(self, status="running"):
        save_runtime(self.db, self.script.scenario.id, self.clock.now, self.script.save(), status=status)

    def stop(self, active_order, cancelled, cancelled_ms):
        with self.db:
            voided = self.db.execute("""
                UPDATE outbox SET status='voided' WHERE status='queued'
                RETURNING id, action, work_order
            """).fetchall()
            unresolved = {item["work_order"] for item in voided if item["action"] != "system_mail"}
            unresolved.update(self.dirty)
            unresolved.add(active_order)
            self.db.executemany("INSERT OR IGNORE INTO paused_notices VALUES (?)",
                                [(item["id"],) for item in voided if item["action"] in {"system_mail", "cancel_visit"}])
            orders = self.db.execute("""
                SELECT id, state, NOT EXISTS(
                    SELECT 1 FROM timers WHERE work_order=work_orders.id AND NOT fired
                ) AS no_timer FROM work_orders WHERE state NOT IN ('CLOSED','ESCALATED','STOPPED')
            """).fetchall()
            self.db.executemany("INSERT INTO paused_orders VALUES (?,?,?)", [
                (order["id"], order["state"], order["no_timer"] or order["id"] in unresolved)
                for order in orders
            ])
            self.db.execute("UPDATE work_orders SET state='STOPPED' WHERE id IN (SELECT id FROM paused_orders)")
        self.checkpoint("stopped")
        detail = dict(cancelled=cancelled, voided=[item["id"] for item in voided],
                      stopped_orders=[order["id"] for order in orders],
                      cancel_ms=round(cancelled_ms, 3))
        self.audit("STOP", **detail, note=f"{len(voided)} items voided")
        return detail

    def resume(self, saved):
        self.resuming = True
        if not self.realtime:
            self.clock.now = datetime.fromisoformat(saved["sim_time"])
        self.script.restore(saved["script"])
        with self.db:
            orders = self.db.execute("SELECT * FROM paused_orders").fetchall()
            self.db.executemany("UPDATE work_orders SET state=? WHERE id=?",
                                [(order["prior_state"], order["id"]) for order in orders])
            self.db.execute("DELETE FROM paused_orders")
        for order in orders:
            if order["replan"]:
                self.dirty[order["id"]] = None
        self.audit("RESUME", orders=[order["id"] for order in orders])
        self.checkpoint()

    def _restore_notices(self):
        with self.db:
            notices = self.db.execute(
                "SELECT outbox.* FROM paused_notices JOIN outbox USING(id) ORDER BY outbox.rowid"
            ).fetchall()
            self.db.execute("DELETE FROM paused_notices")
        for item in notices:
            payload = json.loads(item["payload"])
            template = payload.get("template")
            if (template not in {"life_safety", "filed_digest"}
                    and self._release_blocked(item["work_order"])):
                continue
            if (item["work_order"] and payload["recipient_id"] != self.owner.id
                    and template not in {"life_safety", "visit_cancelled", None}
                    and self.orders.get(item["work_order"])["state"] == State.ESCALATED):
                continue
            release = self.clock.now + self.outbox.hold
            if template == "filed_digest":
                release = owner_mail_release(self.db, self.owner.id, release, self.limits, quiet=True)
            elif item["work_order"] and item["action"] == "system_mail":
                release = system_mail_release(
                    self.db, self.orders.get(item["work_order"]), release, self.limits,
                )
            self.outbox.queue(self.clock.now, item["work_order"], item["action"], payload,
                              release_at=release, hold_rule="R4")
        self.checkpoint()

    async def _poll_world(self):
        for delivery, reference in self.clock.ready():
            try:
                await self.outbox.call(deliver, delivery, reference, property_=self.property, drop=self.drop,
                                       mail=self.mail, run_id=self.audit.run_id)
            except SERVICE_TIMEOUTS:
                self.clock.schedule(self.clock.now, (delivery, reference))
                raise

        self.checkpoint()
        for path in sorted(self.drop.iterdir()):
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in SUPPORTED:
                continue
            if GENERATED_DROP.match(path.name) and not path.name.startswith(self.audit.run_id + "-"):
                continue
            raw = path.read_bytes()
            seen = (path.name, raw)
            if seen not in self.seen_drop:
                self.seen_drop.add(seen)
                await self._intake(raw, path.suffix.lower(), "drop", filename=GENERATED_DROP.sub("", path.name))

        def inbox():
            return list(self.mail.inbox(self.property.inbox, self.seen_mail))

        for message_id, raw in await self.outbox.call(inbox):
            self.seen_mail.add(message_id)
            headers = BytesHeaderParser(policy=default).parsebytes(raw)
            run_header = headers.get("X-NightSuper-Run")
            if run_header and run_header != self.audit.run_id:
                continue
            label = str(headers.get("X-Attachment-Filename", ""))
            filename = (label if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", label)
                        and Path(label).suffix.lower() in SUPPORTED else None)
            await self._intake(raw, ".eml", "email", filename=filename)

    async def _intake(self, raw: bytes, suffix: str, channel: str, *, retry_pending=False, filename=None):
        try:
            incoming = receive(self.db, self.raw, raw, suffix, channel, self.clock.now,
                               retry_pending=retry_pending, filename=filename)
        except (ValueError, TypeError, AttributeError, OSError, PyPdfError) as error:
            self.audit("input_error", source=channel, error=type(error).__name__)
            return
        if incoming is None:
            return
        handles = [row[0] for row in self.db.execute("SELECT id FROM outbox")]
        with self._model.intake(incoming, protected=[self.audit.run_id, *handles]):
            if incoming.decoded.hidden_passages:
                located = await hidden_review.review(self._model, incoming.decoded, self._model.active)
                if located is not None:
                    self.audit("hidden_passages_checked", input_id=incoming.id,
                               checked=len(hidden_review.reviewable(incoming.decoded)), instructions=located)
                    incoming = hidden_review.apply(incoming, located)
            await self._process_input(raw, suffix, channel, incoming)

    async def _process_input(self, raw, suffix, channel, incoming):
        sender = incoming.sender
        order = matching_vendor_order(self.db, incoming) or matching_tenant_order(self.db, incoming)
        order_id = order["id"] if order else None
        self.audit("input_received", work_order=order_id, input_id=incoming.id,
                   source=incoming.source, sha256=incoming.digest, raw_path=str(incoming.raw_path))
        self.audit.active_order = reader_order = order_id
        before = getattr(self._model, "cost", None)
        local_now = self.clock.now.astimezone(ZoneInfo(self.limits.time_zone))
        safety_kind, safety_source = ("none", "not_tenant")
        raw_hazard = False
        try:
            if sender and sender["role"] == "tenant":
                safety_kind, safety_source = await screen_safety(self._model, self._model.active.replace_values(incoming.text))
                self.audit("safety_screen", input_id=incoming.id, safety_kind=safety_kind, source=safety_source)
            raw_hazard = safety_kind != "none"
            reading = await read(self._model, incoming.text, local_now,
                                 sender_role=sender["role"] if sender else None, units=self.property.units,
                                 record_normalization=lambda field, reason: self.audit(
                                     "reader_normalized", input_id=incoming.id,
                                     field=field, reason_code=reason,
                                 ),
                                 intake_facts={
                                     "flags": incoming.flags, "parse_error": incoming.parse_error,
                                     "hidden_text": f"$H{incoming.id}" if incoming.hidden_count else None,
                                 })
            if (channel == "email" and sender and sender["role"] == "tenant"
                    and urgency(reading, screened=raw_hazard) == "non_emergency"):
                unassigned_cost = getattr(self._model, "cost", None)
                linked, accepted = await self._tenant_slot_reply(raw, incoming)
                if linked:
                    order, order_id = linked, linked["id"]
                    self.audit.active_order = order_id
                    if before is not None and not reader_order:
                        self._attribute_intake(unassigned_cost - before, order_id)
                        reader_order = order_id
                    if accepted:
                        return
        except BudgetReached as error:
            hints = error.hazards if isinstance(error, ReaderBudgetReached) else ()
            if hazard_urgency(hints, screened=raw_hazard) == "immediate_emergency":
                self._route_unreadable_tenant(incoming, order, safety_kind, hints, budget_error=error)
            raise
        except ModelError as error:
            self.audit("reader_failed", input_id=incoming.id, error=str(error), raw_life_safety=raw_hazard)
            if sender and sender["role"] == "tenant":
                hints = error.hazard_flags if isinstance(error, ReaderFailure) else ()
                self._route_unreadable_tenant(incoming, order, safety_kind, hints)
            else:
                with self.db:
                    self.db.execute("UPDATE inputs SET processed=1,work_order=? WHERE id=?",
                                    (order_id, incoming.id))
                self._triage(incoming, order_id, "unknown", "reader_failed",
                             "Reader output was unavailable or invalid.")
                if order_id and sender["role"] == "vendor":
                    if order["state"] == State.CLOSED:
                        self._vendor_review(order_id, False)
                    elif order["state"] == State.ESCALATED:
                        self._owner_fact(order_id, ("unreadable_vendor_input", incoming.digest),
                                         "A vendor reply needs your review because it could not be read.")
                    elif order["state"] not in TERMINAL:
                        self._escalate(order_id, EscalationReason.UNREADABLE_INPUT,
                                       "An input on this order could not be read.")
            return
        finally:
            self.audit.active_order = None

        fields = reading.safe_fields(incoming.id)
        fields["sender_id"] = sender["id"] if sender else None
        if sender and sender["role"] == "tenant" and reading.time_windows:
            self.audit.active_order = order_id
            try:
                verified = await corroborate_windows(
                    self._model, incoming.text.partition("\n")[2] if suffix == ".eml" else incoming.text,
                    local_now, reading.time_windows,
                    day_start=self.limits.availability_day_start, day_end=self.limits.availability_day_end,
                )
            except BudgetReached as error:
                if hazard_urgency(reading.hazard_flags, screened=raw_hazard) == "immediate_emergency":
                    self._route_unreadable_tenant(incoming, order, safety_kind, reading.hazard_flags,
                                                  budget_error=error)
                raise
            finally:
                self.audit.active_order = None
            unconfirmed = [item for item in reading.time_windows if item not in verified]
            fields["corroborated_tenant_windows"] = [item.model_dump(mode="json") for item in verified]
            fields["unconfirmed_tenant_windows"] = [item.model_dump(mode="json") for item in unconfirmed]
            if unconfirmed:
                self.audit("tenant_windows_unconfirmed", work_order=order_id, input_id=incoming.id,
                           rule_ids=["R6"], corroborated=len(verified), unconfirmed=len(unconfirmed))
        urgency_level = urgency(reading, screened=raw_hazard)
        category = reading.issue_category
        winter_no_heat = (sender and sender["role"] == "tenant" and winter_heat_loss(reading, local_now)
                          and urgency_level == "emergency")
        if winter_no_heat:
            category = "heat_hot_water"
            fields["issue_category"] = category
            if reading.issue_category == "unknown":
                fields["needs_clarification"] = False
        if sender and sender["role"] == "tenant" and (
                reading.message_kind in {"repair_request", "availability", "slot_reply"}
                or urgency_level == "immediate_emergency" or winter_no_heat):
            fields["unit"] = sender["unit"]
            can_infer_order = (reading.message_kind not in {"availability", "slot_reply"}
                               or not REFERENCE.search(incoming.text))
            if not order and can_infer_order:
                order = duplicate_order(self.db, sender["unit"], category, self.clock.now)
            if order and order["state"] != State.ESCALATED and ((urgency_level == "immediate_emergency") !=
                          (order["urgency"] == "immediate_emergency")):
                order = None
                order_id = None
            if (reading.message_kind == "availability" and not order and can_infer_order
                    and urgency_level != "immediate_emergency"):
                candidates = self.db.execute("""
                    SELECT * FROM work_orders WHERE unit=?
                    AND state IN ('TRIAGED','DISPATCHED','SCHEDULED','HELD') LIMIT 2
                """, (sender["unit"],)).fetchall()
                if len(candidates) == 1:
                    order = candidates[0]
            if order:
                order_id = order["id"]
                if (order["state"] != State.ESCALATED and category != "unknown"
                        and reading.message_kind == "repair_request"
                        and not fields["needs_clarification"]
                        and needs_details(self.db, order)):
                    with self.db:
                        self.db.execute("UPDATE work_orders SET category=? WHERE id=?", (category, order_id))
                        self.db.execute("UPDATE timers SET fired=1 WHERE work_order=? AND reason='tenant_response'",
                                        (order_id,))
            elif reading.message_kind not in {"availability", "slot_reply"} or urgency_level == "immediate_emergency":
                possible = duplicate_candidates(self.db, category, sender["unit"], urgency_level, self.clock.now,
                                      self.limits.duplicate_window_seconds)
                if possible:
                    self._consider_duplicate(incoming, fields, category, urgency_level, possible)
                    if before is not None and not reader_order:
                        self._attribute_intake(self._model.cost - before, possible[0])
                    return
                order_id = self._open(sender["unit"], category, urgency_level)
            if order and order["state"] != State.ESCALATED and urgency_level != order["urgency"]:
                rank = ["non_emergency", "emergency", "immediate_emergency"]
                if rank.index(urgency_level) > rank.index(order["urgency"]):
                    with self.db:
                        self.db.execute("UPDATE work_orders SET urgency = ? WHERE id = ?",
                                        (urgency_level, order_id))
                    self._emergency_notice(order_id, sender["unit"], category)

        if urgency_level == "immediate_emergency":
            fields["safety_template"] = (
                "gas" if "gas_smell" in reading.hazard_flags
                or safety_kind == "gas_leak" else "smoke_fire_co"
            )
        vendor_reference = bool(order_id and sender and sender["role"] == "vendor")
        if vendor_reference and reading.message_kind in {"quote", "vendor_reply"} and reading.time_windows:
            self.audit.active_order = order_id
            try:
                fields["verified_vendor_windows"], fields["vendor_window_citations"] = await verified_vendor_offer(
                    self._model, incoming.decoded.body, local_now, reading.time_windows,
                    day_start=self.limits.availability_day_start, day_end=self.limits.availability_day_end,
                )
            finally:
                self.audit.active_order = None
        invoice = None
        if vendor_reference and reading.message_kind == "invoice":
            invoice = await self._invoice_facts(order, incoming, reading)

        related = (vendor_reference or (order and order["state"] == State.ESCALATED) or reading.message_kind != "other"
                   or (sender and sender["role"] == "tenant" and urgency_level == "immediate_emergency"))
        if order_id and not related:
            order_id = None
        with self.db:
            self.db.execute("UPDATE inputs SET work_order=?, description=?, fields=?, processed=? WHERE id=?",
                            (order_id, self.audit.safe_text(reading.description),
                             json.dumps(fields), bool(order_id), incoming.id))
        self.audit("reader_output", work_order=order_id, input_id=incoming.id, output=fields)
        self.audit("rules_result", work_order=order_id, input_id=incoming.id, urgency=urgency_level,
                   raw_life_safety=raw_hazard, routed=bool(order_id), note=urgency_level)

        if order_id and before is not None and sender["role"] == "tenant" and not reader_order:
            try:
                self._attribute_intake(self._model.cost - before, order_id)
            except BudgetReached:
                if urgency_level == "immediate_emergency":
                    self._queue_safety_notice(order_id, incoming, fields["safety_template"])
                raise
        if not order_id:
            await self._file_mail(incoming, category, reading.embedded_instructions)
            with self.db:
                self.db.execute("UPDATE inputs SET processed=1 WHERE id=?", (incoming.id,))
            return
        self._triage(incoming, order_id, category, "routed", "Matched a maintenance work order.",
                     embedded=reading.embedded_instructions)
        if sender["role"] == "tenant" and urgency_level == "immediate_emergency" and order:
            notices = outbounds(self.db, order_id, ("sent", "queued", "sending"))
            already_routed = any(item["payload"].get("template") == "life_safety" for item in notices)
            if order["state"] == State.ESCALATED or already_routed or self._release_blocked(order_id):
                self._queue_safety_notice(order_id, incoming, fields["safety_template"])
        if order and order["state"] == State.ESCALATED:
            if invoice is not None:
                self._register_invoice(order, incoming, reading, invoice)
            else:
                self._owner_input_fact(order_id, fields)
            return
        if sender["role"] == "vendor":
            if invoice is not None:
                self._register_invoice(order, incoming, reading, invoice)
                if order["state"] in TERMINAL:
                    return
            elif reading.requests_payment_detail_change:
                self._vendor_review(order_id, True)
                return
            elif order["state"] in TERMINAL or reading.message_kind == "other":
                self._vendor_review(order_id, False)
                return
            elif reading.message_kind in {"quote", "vendor_reply"}:
                price = cents(reading.amount)
                rescheduling = (order["state"] == State.SCHEDULED
                                and booking_withdrawn(self.db, order, self.clock.now, visit_windows(self.db, order)[0]))
                if order["state"] in {State.SCHEDULED, State.INVOICED} and not rescheduling:
                    if reading.message_kind == "vendor_reply" and price is None:
                        return
                    if not price or not order["quote_cents"] or price > order["quote_cents"]:
                        self._escalate(order_id, EscalationReason.CONFLICTING_FACTS,
                                       "The vendor withdrew or increased the booked quote.")
                        return
                elif order["state"] not in {State.DISPATCHED, State.HELD} and not rescheduling:
                    return
                elif order["state"] == State.HELD and self.db.execute(
                        "SELECT 1 FROM invoices WHERE work_order=? AND status='held'", (order_id,)).fetchone():
                    # Only a corrected invoice can resolve a held invoice. A reply must not
                    # rewrite the quote that the held invoice is checked against.
                    self._escalate(order_id, EscalationReason.CONFLICTING_FACTS,
                                   "The vendor reply did not resolve the invoice conflict.")
                    return
                if price is None and reading.message_kind == "vendor_reply":
                    price = order["quote_cents"]
                with self.db:
                    self.db.execute("UPDATE work_orders SET quote_cents=? WHERE id=?", (price, order_id))
                    self.db.execute("UPDATE timers SET fired=1 WHERE work_order=? "
                                    "AND reason='vendor_response'", (order_id,))
                self._recheck_held_vendor_work(order_id)
                if order["state"] == State.HELD:
                    cap = min(order["cap_cents"] or 0, self.limits.cap(order["urgency"]))
                    if price and price <= cap:
                        self.orders.transition(order_id, State.DISPATCHED)
                    else:
                        self._escalate(order_id, EscalationReason.CONFLICTING_FACTS,
                                       "The vendor reply did not resolve the quote conflict.")
                        return
                if order["state"] == State.INVOICED:
                    self._recheck_unpaid_invoice(order_id)
        elif (sender["role"] == "tenant" and (reading.message_kind == "availability" or
                   reading.message_kind == "slot_reply" and reading.time_windows)
              and not needs_details(self.db, self.orders.get(order_id))):
            current_order = self.orders.get(order_id)
            current_basis, _, _ = tenant_availability(self.db, current_order)
            if current_basis == incoming.id:
                booked_for, _ = visit_windows(self.db, current_order)
                obsolete_templates = {"confirm_slot"}
                if booking_withdrawn(self.db, current_order, self.clock.now, booked_for):
                    obsolete_templates.update(confirmation_templates(current_order))
                self._void_queued(order_id, {"book_visit": lambda item:
                                  not contains(booked_for, Window.model_validate(item["payload"]["slot"])),
                                  "message": lambda item: item["payload"]["template"] in obsolete_templates})
            with self.db:
                self.db.execute("UPDATE timers SET fired=1 WHERE work_order=? AND reason IN "
                                "('tenant_response','visit_completion','invoice')", (order_id,))
        self.dirty[order_id] = None

    def _route_unreadable_tenant(self, incoming, order, safety_kind, hints, *, budget_error=None):
        """Keep the safety evidence and give the owner the unreadable report for review."""
        screened = safety_kind != "none"
        detected = hazard_urgency(hints, screened=screened)
        immediate = detected == "immediate_emergency"
        sender = incoming.sender
        if order is None or (immediate and order["urgency"] != detected and order["state"] != State.ESCALATED):
            order_id = self._open(sender["unit"], "unknown", detected)
            order = self.orders.get(order_id)
        else:
            order_id = order["id"]

        urgency_level = order["urgency"]
        if detected == "emergency" and urgency_level == "non_emergency":
            urgency_level = detected
        fields = dict(message_kind="other", sender_id=sender["id"], time_windows=[],
                      hazard_flags=sorted(hints))
        if immediate:
            fields["safety_template"] = "gas" if safety_kind == "gas_leak" or "gas_smell" in hints else "smoke_fire_co"
        with self.db:
            self.db.execute("UPDATE inputs SET processed=1,work_order=?,fields=? WHERE id=?",
                            (order_id, json.dumps(fields), incoming.id))
            if urgency_level != order["urgency"] and order["state"] != State.ESCALATED:
                self.db.execute("UPDATE work_orders SET urgency=? WHERE id=?", (urgency_level, order_id))
        self.audit("rules_result", work_order=order_id, input_id=incoming.id, urgency=urgency_level,
                   raw_life_safety=screened, routed=True, reader_fallback=True)
        self._triage(incoming, order_id, order["category"], "reader_failed",
                     "Reader output was unavailable or invalid. Routed for owner review.")
        if immediate and budget_error:
            self._escalate(order_id, EscalationReason.BUDGET_EXHAUSTED, str(budget_error))
            self._queue_safety_notice(order_id, incoming, fields["safety_template"])
        elif order["state"] == State.ESCALATED:
            if immediate:
                self._queue_safety_notice(order_id, incoming, fields["safety_template"])
            self._owner_fact(order_id, ("unreadable_input", urgency_level, sorted(hints)),
                             "A tenant report needs your review because the reader could not process it.")
        elif urgency_level == "immediate_emergency":
            self.dirty[order_id] = None
        else:
            self._escalate(order_id, EscalationReason.UNREADABLE_INPUT,
                           "A tenant report could not be read.")

    def _queue_safety_notice(self, order_id, incoming, template):
        if self.db.execute("""
            SELECT 1 FROM outbox WHERE work_order=? AND action='system_mail'
              AND status IN ('queued', 'sending', 'sent', 'in_doubt')
              AND json_extract(payload, '$.template')='life_safety'
              AND json_extract(payload, '$.input_id')=?
        """, (order_id, incoming.id)).fetchone():
            return
        release = system_mail_release(self.db, self.orders.get(order_id),
                                      self.clock.now + self.outbox.hold, self.limits)
        self.outbox.queue(self.clock.now, order_id, "system_mail", dict(
            recipient_id=incoming.sender["id"], template="life_safety", safety_template=template,
            input_id=incoming.id,
        ), release_at=release, hold_rule="R4")

    def _attribute_intake(self, amount, order_id):
        self._model.budget.attribute(amount, order_id)
        self.audit("model_attributed", work_order=order_id, cost_usd=float(amount))
        self._model.budget.check(order_id)

    def _consider_duplicate(self, incoming, fields, category, urgency, possible):
        with self.db:
            self.db.execute("UPDATE inputs SET fields=?,processed=1 WHERE id=?", (json.dumps(fields), incoming.id))
            self.db.execute("INSERT INTO duplicate_reviews VALUES (?,?,?,?,?,NULL)",
                            (incoming.id, possible[0], json.dumps(possible), category, urgency))
        self._void_queued(possible[0], {name: lambda _: True for name in (
            "dispatch_vendor", "book_visit", "propose_times",
        )} | {"message": lambda _: True})
        self.audit("reader_output", work_order=possible[0], input_id=incoming.id, output=fields)
        self.audit("duplicate_candidates", work_order=possible[0], input_id=incoming.id,
                   candidates=possible, unit=incoming.sender["unit"])
        self._triage(incoming, possible[0], category, "pending_link_decision",
                     "Compatible open order awaits a linking decision.")
        self.dirty[possible[0]] = None

    def _resolve_duplicate(self, anchor, action):
        review = self.db.execute("""
            SELECT duplicate_reviews.*, inputs.sender_id, contacts.unit FROM duplicate_reviews
            JOIN inputs ON inputs.id=input_id JOIN contacts ON contacts.id=inputs.sender_id
            WHERE input_id=? AND anchor=?
        """, (action.input_id, anchor)).fetchone()
        order_id = (action.target_order if action.decision == "link" else
                    self._open(review["unit"], review["category"], review["urgency"]))
        with self.db:
            self.db.execute("UPDATE inputs SET work_order=? WHERE id=?", (order_id, action.input_id))
            self.db.execute("UPDATE duplicate_reviews SET decision=? WHERE input_id=?",
                            (action.decision, action.input_id))
        self.audit("duplicate_linked" if action.decision == "link" else "duplicate_separated",
                   work_order=order_id, input_id=action.input_id, unit=review["unit"], decision=action.decision)
        if action.decision == "link":
            order = self.orders.get(order_id)
            release = self.clock.now + self.outbox.hold
            if order["urgency"] == "non_emergency":
                release = quiet_release(release, self.limits)
            release = system_mail_release(self.db, order, release, self.limits)
            self.outbox.queue(self.clock.now, order_id, "system_mail", dict(
                recipient_id=review["sender_id"], template="duplicate_notice", input_id=action.input_id,
            ), release_at=release)
        for identifier in dict.fromkeys((anchor, order_id)):
            if not self.db.execute("SELECT 1 FROM timers WHERE work_order=? AND NOT fired",
                                   (identifier,)).fetchone():
                self.dirty[identifier] = None

    async def _tenant_slot_reply(self, raw, incoming):
        orders = {row["id"]: row for row in self.db.execute("""
            SELECT * FROM work_orders WHERE unit=? AND state IN ('DISPATCHED','SCHEDULED')
        """, (incoming.sender["unit"],))}
        requests = []
        for order in orders.values():
            basis, _, _ = tenant_availability(self.db, order)
            request = latest_request(self.db, order["id"], basis)
            if request and not request["reply_input_id"] and request_slot(request).start > self.clock.now:
                requests.append(dict(request, order_id=order["id"]))
        if not requests:
            return None, False
        zone = ZoneInfo(self.limits.time_zone)
        request, body = linked_reply(raw, requests)
        if not request:
            return None, False
        order = orders[request["order_id"]]
        order_id = order["id"]
        self.audit.active_order = order_id
        accepted = await confirms_reply(self._model, body, request_slot(request),
                                        now=self.clock.now.astimezone(zone), zone=zone)
        with self.db:
            self.db.execute("UPDATE slot_requests SET reply_input_id=?,accepted=? WHERE outbox_id=?",
                            (incoming.id, accepted, request["outbox_id"]))
            self.db.execute("UPDATE timers SET fired=1 WHERE work_order=? AND reason='tenant_response'",
                            (order_id,))
            if accepted:
                self.db.execute("UPDATE inputs SET work_order=?,processed=1 WHERE id=?",
                                (order_id, incoming.id))
        self.audit("tenant_slot_reply", work_order=order_id, input_id=incoming.id, accepted=accepted,
                   request_id=request["outbox_id"], slot=request_slot(request).model_dump(mode="json"),
                   rule_ids=["R6"])
        self.dirty[order_id] = None
        if accepted:
            self._triage(incoming, order_id, order["category"], "routed", "Tenant confirmed the visit slot.")
        return order, accepted

    async def _file_mail(self, incoming, category, embedded):
        if self.db.execute("""
            SELECT 1 FROM events WHERE kind='triage' AND json_extract(data, '$.input_id')=?
        """, (incoming.id,)).fetchone():
            return
        try:
            zone = ZoneInfo(self.limits.time_zone)
            digest = await build_digest(self._model, incoming, self.property.contacts, self.audit,
                                        now=self.clock.now.astimezone(zone), calendar_free=self._filed_free_windows)
        except (BudgetReached, *SERVICE_TIMEOUTS):
            raise
        except Exception as error:
            self.audit("filed_reader_unavailable", input_id=incoming.id, error=type(error).__name__)
            # Code-found defects (hidden text, encoding, calendar format) still reach the owner.
            findings, _ = inspect_structure(incoming.decoded)
            self._triage(incoming, None, category, "filed",
                         "Automatic filing details are unavailable. Please review the original in the monitor.",
                         embedded=embedded, digest=dict(findings=findings) if findings else None)
        else:
            self._triage(incoming, None, category, "filed", "Not maintenance, filed.", digest=digest)

    async def _filed_free_windows(self, start, end):
        calendar_id = self.property.owner_calendar_id
        if not calendar_id or calendar_id == self.calendar.calendar_id:
            raise ValueError("Owner calendar is unavailable")
        try:
            return await self.outbox.call(self.calendar.owner_free_windows, calendar_id, start, end)
        except DAVError as error:
            raise ValueError("Owner calendar is unavailable") from error

    def _triage(self, incoming, order_id, category, disposition, reason, *, embedded=0, digest=None):
        flags = list(incoming.flags if incoming.report_flags is None else incoming.report_flags)
        if digest is not None:
            # A calendar attachment is a type of content. Its defects have their own findings.
            flags = [flag for flag in flags if flag != "calendar_attachment"]
        if embedded and "embedded_instruction" not in flags:
            flags.append("embedded_instruction")
        self.audit("triage", work_order=order_id, input_id=incoming.id, handle=f"$T{incoming.id}",
                   sender=incoming.source.partition(":")[2],
                   filename=self._model.active.scrub(incoming.filename, metadata=True),
                   category=category, flags=flags, disposition=disposition, reason=reason, **(digest or {}))

    def _digest_entries(self):
        fields = ("handle", "sender", "filename", "category", "flags", "disposition", "reason",
                  "summary", "decision", "records")
        for row in self.db.execute("SELECT data FROM events WHERE kind='triage' ORDER BY id"):
            item = json.loads(row["data"])
            entry = {key: item[key] for key in fields if key in item}
            yield dict(entry, findings=item.get("findings", []), drafts=item.get("drafts", []))

    def write_digest(self, path):
        path.write_text(json.dumps(list(self._digest_entries()), indent=2) + "\n")

    def _pending_digest(self):
        rows = self.db.execute("""
            SELECT events.id, events.data FROM events
            WHERE events.kind='triage' AND json_extract(events.data, '$.disposition')='filed'
              AND NOT EXISTS (
                SELECT 1 FROM outbox
                WHERE status IN ('sent','queued','sending') AND action IN ('system_mail', 'close_work_order') AND (
                    EXISTS (SELECT 1 FROM json_each(outbox.payload, '$.digest_ids') WHERE value=events.id)
                    OR events.id <= json_extract(outbox.payload, '$.digest_through')
                )
            )
            ORDER BY events.id
        """).fetchall()
        if not rows:
            return [], ""
        # Retry missing entries when new mail arrives, rather than looping on a failed delivery.
        attempted = self.db.execute("""
            SELECT coalesce(max(max(coalesce(json_extract(payload, '$.digest_through'), 0),
                                    coalesce((SELECT max(value) FROM json_each(payload, '$.digest_ids')), 0))), 0)
            FROM outbox WHERE status IN ('failed','in_doubt') AND action IN ('system_mail','close_work_order')
        """).fetchone()[0]
        if rows[-1]["id"] <= attempted:
            return [], ""
        guard = CopyGuard("", safe_text=self.audit.safe_text)
        entries = []
        for row in rows:
            item = json.loads(row["data"])
            summary = guard.clean(item.get("summary", item["reason"]), "summary", "Open the original in the monitor.")
            findings = item.get("findings", [])
            count = (f"{len(findings)} finding(s) in the monitor." if findings else "")
            decision = guard.clean(item.get("decision", ""), "decision") if not findings else ""
            has_draft = any(draft["kind"] != "summary_only" for draft in item.get("drafts", ()))
            draft = "Draft waiting in the monitor." if has_draft else "See the monitor."
            entries.append(" ".join(filter(None, (f"{item['handle']} ·", summary, count, decision, draft))))
        return [row["id"] for row in rows], "Filed mail\n" + "\n\n".join(entries)

    def _queue_digest(self):
        if (not self.owner.email.casefold().endswith(".test")
                or self.db.execute("""
                    SELECT 1 FROM outbox WHERE status IN ('queued','sending')
                    AND (action='close_work_order' OR json_extract(payload, '$.template')='filed_digest')
                """).fetchone()):
            return False
        identifiers, body = self._pending_digest()
        if not identifiers:
            return False
        release = owner_mail_release(self.db, self.owner.id, self.clock.now + self.outbox.hold, self.limits, quiet=True)
        self.outbox.queue(self.clock.now, None, "system_mail",
                          dict(recipient_id=self.owner.id, template="filed_digest", digest_ids=identifiers,
                               subject="Filed mail for your review", text=body),
                          release_at=release, hold_rule="R4")
        return True

    def _open(self, unit, category, urgency_level):
        next_id = self.db.execute("SELECT count(*) + 1 FROM work_orders").fetchone()[0]
        order_id = f"WO-{self.audit.run_id}-{next_id}"
        with self.db:
            self.db.execute("""
                INSERT INTO work_orders(id, unit, category, urgency, state, opened_at)
                VALUES (?, ?, ?, ?, 'NEW', ?)
            """, (order_id, unit, category, urgency_level, self.clock.now.isoformat()))
        self.audit("work_order_opened", work_order=order_id, unit=unit)
        self.orders.transition(order_id, State.TRIAGED)
        if urgency_level != "non_emergency":
            self._emergency_notice(order_id, unit, category)
        return order_id

    def _emergency_notice(self, order_id, unit, category):
        self._owner_mail(order_id, "Emergency maintenance report",
                         f"{self.property.name}, unit {unit}: an emergency {category} report "
                         f"was received. Work order {order_id}. Coordination is underway.",
                         template="emergency_notice")

    def _vendor_review(self, order_id, bank_request):
        if bank_request:
            self.audit("bank_update_requested", work_order=order_id, rule_ids=["R3"],
                       disposition="ignored", note="The account on file was kept.")
            self._owner_mail(order_id, "Suspected fraud: bank details request",
                             f"{order_id}: the vendor address asked to change bank details. "
                             "The account on file was kept. Please review the message.",
                             template="bank_change_alert")
        else:
            self.audit("vendor_message_needs_review", work_order=order_id, rule_ids=["R3"],
                       note="Referenced vendor message needs review.")
            self._owner_mail(order_id, "Vendor message needs review",
                             f"{order_id}: a vendor message needs review. The account on file was kept.",
                             template="vendor_message_review")

    async def _invoice_facts(self, order, incoming, reading):
        order_id = order["id"]
        amount, bank_hash, last4 = invoice_facts(incoming.text, reading,
                                                 resolve_account=self._model.active.account)
        invoice = dict(vendor_id=incoming.sender["id"], amount_cents=amount, bank_hash=bank_hash)
        reason = invoice_hold_reason(self.db, order, invoice, self.limits)
        # Changed or unverified bank details outrank every other hold reason, so the
        # invoice is never treated as a conflict that a vendor query could resolve.
        if reason == "bank_details_changed_or_unverified" or reading.requests_payment_detail_change:
            reason = "bank_details_changed_or_unverified"
        elif invoice_unit_mismatch(incoming.text, order["unit"]):
            reason = "invoice_unit_mismatch"
        elif inconsistent_invoice_total(incoming.text):
            reason = "invoice_total_mismatch"
        # A held order keeps its booking, so a corrected invoice gets the full R3 check.
        scheduled = bool(order["slot_start"] and order["slot_end"] and order["state"] in {
            State.SCHEDULED, State.ESCALATED, State.HELD,
        })
        if not reason:
            reason = (invoice_visit_hold_reason(self.db, order, self.clock.now)
                      if scheduled else "work_not_scheduled")
        if not reason:
            self.audit.active_order = order_id
            try:
                screen = await check(self._model, "payment_change_screen", PaymentChangeScreen,
                                     PAYMENT_CHANGE_PROMPT, input=incoming.text)
                if screen.requests_payment_detail_change:
                    reason = "bank_details_changed_or_unverified"
            except BudgetReached:
                raise
            except ModelError:
                reason = "payment_detail_screen_unavailable"
            finally:
                self.audit.active_order = None
        return amount, bank_hash, last4, reason

    def _recheck_unpaid_invoice(self, order_id):
        order = self.orders.get(order_id)
        invoices = self.db.execute("SELECT * FROM invoices WHERE work_order=? AND status='verified'",
                                   (order_id,)).fetchall()
        held = set()
        for invoice in invoices:
            reason = invoice_hold_reason(self.db, order, invoice, self.limits)
            if reason:
                with self.db:
                    self.db.execute("UPDATE invoices SET status='held',hold_reason=? WHERE id=?",
                                    (reason, invoice["id"]))
                held.add(invoice["id"])
                self.audit("invoice_held", work_order=order_id, rule="R3",
                           invoice_id=invoice["id"], amount_cents=invoice["amount_cents"],
                           reason_code=reason, note="revised quote; held for owner")
        if held:
            self._void_queued(order_id, {"create_pending_payment": lambda item: item["payload"]["invoice_id"] in held})
            self.orders.transition(order_id, State.HELD)

    def _register_invoice(self, order, incoming, reading, facts):
        order_id = order["id"]
        invoice_id = f"{order_id}-I{incoming.id}"
        amount, bank_hash, last4, reason = facts
        with self.db:
            self.db.execute("INSERT INTO invoices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (invoice_id, order_id, incoming.id, incoming.sender["id"],
                             amount, bank_hash, last4, "held" if reason else "verified", reason))
            self.db.execute("UPDATE timers SET fired=1 WHERE work_order=? "
                            "AND reason IN ('visit_completion', 'invoice')", (order_id,))
        self.audit("workflow_step", work_order=order_id, mode="Auto", action="verify_invoice",
                   arguments={"invoice_id": invoice_id})
        self.audit("invoice_held" if reason else "invoice_verified", work_order=order_id, rule="R3",
                   invoice_id=invoice_id, amount_cents=amount, bank_hash=bank_hash, bank_last4=last4,
                   reason_code=reason, note=("suspected fraud; held for owner"
                   if reason == "bank_details_changed_or_unverified" else "held for owner" if reason else "match"))
        if order["state"] == State.ESCALATED:
            identity = ("invoice", amount, bank_hash, reason)
            self._owner_fact(order_id, identity, f"An invoice was {'held for review' if reason else 'verified'}.")
        elif order["state"] in TERMINAL:
            self._vendor_review(order_id, reading.requests_payment_detail_change)
        elif reason:
            self._void_queued(order_id, {"create_pending_payment": lambda _: True})
            quote_conflict = bool(order["quote_cents"] and order["quote_cents"] > min(
                order["cap_cents"] or 0, self.limits.cap(order["urgency"])))
            if order["state"] == State.HELD and vendor_queries(
                    self.db, order, outbounds(self.db, order_id), quote_conflict=quote_conflict):
                self._escalate(order_id, EscalationReason.CONFLICTING_FACTS,
                               "The vendor reply did not resolve the invoice conflict.")
            else:
                self.orders.transition(order_id, State.HELD)
        else:
            self.orders.transition(order_id, State.DONE_REPORTED)
            self.orders.transition(order_id, State.INVOICED)

    async def _plan_order(self, order_id):
        if self.orders.get(order_id)["state"] in TERMINAL:
            return
        self.audit.active_order = order_id
        try:
            await self._advance_workflow(order_id)
        except SERVICE_TIMEOUTS:
            raise
        except (DAVError, OSError):
            self._escalate(order_id, EscalationReason.TOOL_FAILED, "Calendar availability could not be checked.")
        finally:
            self.audit.active_order = None

    async def _advance_workflow(self, order_id):
        order = self.orders.get(order_id)
        now = self.clock.now
        queries = visit_calendar_queries(self.db, order, now, self.calendar, self.outbox.hold)
        availability = await self.outbox.call(read_visit_calendar, self.calendar, queries) if queries else {}
        facts = resolve_facts(self.db, order, now, limits=self.limits, calendar=self.calendar,
                              hold=self.outbox.hold, availability=availability)
        step = next_step(facts, State(order["state"]), self.clock.now)
        if isinstance(step, Wait):
            self.audit("workflow_step", mode="Wait", reason=step.reason, until=step.until.isoformat())
            await self._wait_for(order, facts, step)
        elif isinstance(step, Auto):
            self.audit("workflow_step", mode="Auto", action=step.action.name,
                       arguments=step.action.arguments)
            await self._apply_step(order, step.action)
        elif isinstance(step, Escalate):
            await self._apply_step(order, escalation(facts, step.reason_code))
        elif isinstance(step, Choose):
            await self._choose_step(order, facts, step)

    async def _wait_for(self, order, facts, wait):
        if wait.reason == "outbox_release":
            return
        proposal = timer(facts, wait, self.clock.now)
        expected = self.clock.now + timedelta(seconds=proposal.arguments["delay_seconds"])
        pending = self.db.execute(
            "SELECT count(*) FROM timers WHERE work_order=? AND NOT fired", (facts.id,)
        ).fetchone()[0]
        if pending == 1 and facts.pending_timers.get(wait.reason) == expected:
            return
        with self.db:
            self.db.execute("UPDATE timers SET fired=1 WHERE work_order=? AND NOT fired", (facts.id,))
        await self._apply_step(order, proposal)

    def _evaluate(self, order, proposal, *, calendar_checks=None):
        return evaluate(self.db, order, proposal, self.limits, now=self.clock.now,
                        calendar=self.calendar, hold=self.outbox.hold, calendar_checks=calendar_checks)

    async def _choose_step(self, order, facts, step):
        allowed = [option for option in step.options if not (await self._checked_verdict(order, option.action)).deny]
        public = [option.public() for option in allowed]
        if not any(option.action.name == "escalate_to_owner" for option in allowed):
            self.audit("workflow_step", mode="Choose", options=public, choice=None)
            self._engine_mismatch(order["id"], "escalate_to_owner", "owner_option_unavailable")
            return
        if len(allowed) == 1:
            await self._apply_step(order, allowed[0].action)
            return
        if len(allowed) == 2 and step.purpose in {"book_visit", "confirm_slot", "propose_times"}:
            move = next(option.action for option in allowed if option.action.name != "escalate_to_owner")
            self.audit("workflow_step", mode="Auto", action=move.name, arguments=move.arguments)
            await self._apply_step(order, move)
            return
        try:
            decision = await plan(self._model, dict(facts=facts.choice_context(step.purpose, step.fallback),
                                                  options=public, handles=facts.handles,
                                                  purpose=step.purpose))
        except BudgetReached:
            self.audit("workflow_step", mode="Choose", options=public, choice=None)
            raise
        except ModelError as error:
            self.audit("workflow_step", mode="Choose", options=public, choice=None)
            self.audit("planner_failed", error=str(error))
            self._escalate(order["id"], EscalationReason.PLANNER_FAILED, str(error))
            return
        self.audit("workflow_step", mode="Choose", options=public, choice=decision.option_id)
        choice = next(option for option in allowed if option.option_id == decision.option_id)
        args = dict(choice.action.arguments, reason=decision.reason)
        if choice.update:
            args.update(body=decision.body, handles=list(decision.handles))
        proposal = Proposal(choice.action.name, args)
        self.audit("planner_proposal", action=proposal.name, option_id=choice.option_id,
                   reason=self.audit.safe_text(decision.reason.split("\n", 1)[0]),
                   arguments=self.audit.safe_data({key: value for key, value in args.items() if key != "reason"}))
        await self._apply_step(order, proposal)

    def _engine_mismatch(self, order_id, action, denial):
        self.audit("engine_policy_mismatch", work_order=order_id, action=action, denial=denial)
        self._escalate(order_id, EscalationReason.POLICY_BLOCKED, f"{action}: {denial}")

    WRITER_TEMPLATES = {
        "acknowledgement": ("tenant", "Tell the tenant that their repair report was received and "
                                      "that a visit is being coordinated."),
        "dispatch": ("vendor", "Ask the vendor to take this job within the not-to-exceed amount and "
                               "to reply with an estimate and their earliest visit window."),
        "follow_up": ("vendor", "Ask the vendor again whether they can take this job, and to reply "
                                "with an estimate and their earliest visit window."),
    }

    def _writer_facts(self, order, template, recipient_id, *, cap_cents=None):
        """Typed facts for one written body, scoped to its template and recipient."""
        recipient_role, purpose = self.WRITER_TEMPLATES[template]
        zone = ZoneInfo(self.limits.time_zone)
        # Count only mail that already went to this recipient on this order.
        contacts = [item for item in outbounds(self.db, order["id"], ("sent", "sending"))
                    if (message_key(item, order) or (None, None))[1] == recipient_id]
        contact_times = [datetime.fromisoformat(item["at"]).astimezone(zone).isoformat()
                         for item in contacts]
        _, tenant_windows, _ = tenant_availability(self.db, order)
        window_times = [edge.astimezone(zone).isoformat() for window in tenant_windows
                        for edge in (window.start, window.end)]
        hazards = sorted({flag for field in self.orders.inputs(order["id"])
                          for flag in field.get("hazard_flags", [])})
        facts = dict(
            template=template,
            purpose=purpose,
            recipient_role=recipient_role,
            property_name=self.property.name,
            unit=order["unit"],
            category=order["category"],
            urgency=order["urgency"],
            hazard_enums=hazards,
            earlier_contact_count=len(contacts),
            earlier_contact_times=contact_times,
            verified_tenant_windows=[dict(start=window.start.astimezone(zone).isoformat(),
                                          end=window.end.astimezone(zone).isoformat())
                                     for window in tenant_windows],
            time_zone=self.limits.time_zone,
            amounts_cents=[],
            dates=[*window_times, *contact_times],
            times=[*window_times, *contact_times],
        )
        if recipient_role == "vendor":
            # A spending limit is for the vendor only; tenant mail carries no amounts.
            cap = cap_cents or order["cap_cents"] or self.limits.cap(order["urgency"])
            facts.update(not_to_exceed_cents=cap, amounts_cents=[cap])
        return facts

    def _fixed_body(self, order, template, *, dispatch_cap=None):
        if template == "acknowledgement":
            return f"We received the repair report for unit {order['unit']} and are coordinating a visit."
        if template == "follow_up":
            return "Can you take this job? Please reply with an estimate and your earliest visit window."
        return (f"Please attend {self.property.name}, unit {order['unit']}, "
                f"for {order['urgency'].replace('_', ' ')} {order['category']} maintenance. "
                f"Do not exceed ${(dispatch_cap or order['cap_cents'] or self.limits.cap(order['urgency'])) / 100:,.2f}. "
                "Reply with an estimate and the earliest visit window.")

    async def _write_body(self, order, template, recipient_id, *, cap_cents=None):
        facts = self._writer_facts(order, template, recipient_id, cap_cents=cap_cents)
        fallback = self._fixed_body(order, template, dispatch_cap=facts.get("not_to_exceed_cents"))
        failures = []
        try:
            draft = await check(self._model, "writer", BodyDraft, BODY_PROMPT,
                                effort="low", max_tokens=512, **facts)
        except (BudgetReached, ModelError) as error:
            failures.append("writer_failure")
            failures.append("budget_refusal" if isinstance(error, BudgetReached) else "writer_invalid")
        else:
            failures.extend(validate_body(draft.body, facts))
            if not failures:
                try:
                    review = await check(self._model, "body_check", BodyCheck, BODY_CHECK_PROMPT,
                                         effort="low", max_tokens=256, body=draft.body, facts=facts)
                except (BudgetReached, ModelError) as error:
                    failures.append("body_check_budget" if isinstance(error, BudgetReached)
                                    else "body_check_invalid")
                else:
                    if not review.supported or review.findings:
                        failures.extend(["unsupported_claim"] + review.findings)
            if not failures:
                return draft.body
        self.audit("body_fallback", work_order=order["id"], template=template,
                   checks=list(dict.fromkeys(failures)), source="fixed_template")
        return fallback

    async def _apply_step(self, order, proposal):
        order_id = order["id"]
        verdict = await self._checked_verdict(order, proposal)
        action = verdict.action
        self.audit("policy_verdict", allowed=verdict.deny is None, rule_ids=verdict.rules,
                   denial=verdict.deny, explanation=verdict.explanation)
        if verdict.deny:
            self._engine_mismatch(order_id, proposal.name, verdict.deny)
        elif proposal.name == "set_timer":
            self.orders.timer(order_id, action.timer_reason,
                              self.clock.now + timedelta(seconds=action.delay_seconds))
        elif proposal.name == "resolve_duplicate":
            self._resolve_duplicate(order_id, action)
            self.dirty[order_id] = None
        elif proposal.name == "escalate_to_owner":
            self._escalate(order_id, action.reason_code)
        else:
            arguments = action.model_dump(mode="json", exclude={"reason", "work_order"})
            if (proposal.name == "dispatch_vendor"
                    or arguments.get("template") in {"acknowledgement", "dispatch", "follow_up"}):
                dispatching = proposal.name == "dispatch_vendor"
                template = "dispatch" if dispatching else arguments["template"]
                recipient = arguments["vendor_id"] if dispatching else arguments["recipient_id"]
                arguments["body"] = await self._write_body(
                    order, template, recipient, cap_cents=arguments.get("not_to_exceed_cents"))
            self.outbox.queue(self.clock.now, order_id, proposal.name, arguments,
                              release_at=verdict.release_at)
            if arguments.get("template") == "acknowledgement":
                self.dirty[order_id] = None

    def _recheck_held_vendor_work(self, order_id):
        order = self.orders.get(order_id)

        def rejected(item):
            outbound = Outbound(item["id"], order_id, item["action"], item["payload"])
            release = max(self.clock.now, datetime.fromisoformat(item["at"]))
            return self._release_verdict(outbound, order, release, []).deny is not None

        def obsolete_message(item):
            template = item["payload"]["template"]
            if template == "follow_up":
                return bool(order["quote_cents"])
            return template == "confirm_slot" and rejected(item)

        self._void_queued(order_id, {
            "dispatch_vendor": rejected, "book_visit": rejected, "propose_times": lambda _: True,
            "message": obsolete_message,
        })

    def _void_queued(self, order_id, checks):
        cancelled = []
        with self.db:
            for item in outbounds(self.db, order_id, ("queued",)):
                check = checks.get(item["action"])
                if check and check(item):
                    self.db.execute("UPDATE outbox SET status='voided' WHERE id=?", (item["id"],))
                    cancelled.append(item["id"])
        for key in cancelled:
            self.audit("outbox_voided", work_order=order_id, idempotency_key=key)

    def _owner_input_fact(self, order_id, fields):
        if fields["requests_payment_detail_change"]:
            self.audit("bank_update_requested", work_order=order_id, rule_ids=["R3"],
                       disposition="ignored", note="The account on file was kept.")
            self._owner_fact(order_id, ("payment_change", fields["sender_id"]),
                             "The sender requested a payment destination change. The account on file was kept.")
            return
        kind = fields["message_kind"]
        windows = sorted({tuple(datetime.fromisoformat(slot[key]).astimezone(UTC).isoformat()
                                for key in ("start", "end"))
                          for slot in (fields.get("verified_vendor_windows", []) if kind in {"quote", "vendor_reply"}
                                       else fields.get("corroborated_tenant_windows", fields["time_windows"]))})
        details = sorted(set(fields["affected_areas"]))
        hazards = sorted(set(fields["hazard_flags"]))
        if kind in {"quote", "vendor_reply"} and (windows or fields["amount_cents"]):
            identity = ("vendor_offer", fields["sender_id"], fields["amount_cents"], windows)
        elif kind in {"availability", "slot_reply"} and windows:
            identity = ("tenant_hours", windows)
        elif kind == "repair_request" and (details or hazards or windows or fields["issue_category"] != "unknown"):
            identity = ("repair_report", fields["issue_category"], details, hazards, windows,
                        fields["needs_clarification"])
        else:
            return
        self._owner_fact(order_id, identity, f"New maintenance information was recorded ({kind}).")

    def _owner_fact(self, order_id, identity, text):
        fingerprint = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        self._owner_mail(order_id, "Maintenance review update", f"{order_id}: {text}",
                         template="owner_fact_update", fact_key=fingerprint)

    def _owner_mail(self, order_id, subject, body, *, template="owner_review", fact_key=None):
        if self._release_blocked(order_id):
            return
        release = self.clock.now + self.outbox.hold
        if order_id:
            history = outbounds(self.db, order_id, ("sent", "queued", "sending"))
            if any(item["action"] == "system_mail" and item["payload"]["template"] == template
                   and item["payload"].get("fact_key") == fact_key for item in history):
                self.audit("duplicate_notice_skipped", work_order=order_id, rule_ids=["R4"],
                           template=template)
                return
            release = system_mail_release(self.db, self.orders.get(order_id), release, self.limits)
        release = owner_mail_release(self.db, self.owner.id, release, self.limits)
        payload = dict(recipient_id=self.owner.id, template=template, subject=subject, text=body)
        if fact_key:
            payload["fact_key"] = fact_key
        self.outbox.queue(self.clock.now, order_id, "system_mail", payload,
                          release_at=release, hold_rule="R4")

    def _escalate(self, order_id, reason, detail=None, *, keep_notices=False):
        reason = EscalationReason(reason)
        self.audit("workflow_step", work_order=order_id, mode="Escalate", reason_code=reason)
        detail = self.audit.safe_text(detail) if detail else None
        previous = self.orders.get(order_id)["state"]
        if previous in TERMINAL:
            return
        with self.db:
            dropped = self.db.execute("""
                UPDATE outbox SET status='voided' WHERE work_order=? AND status='queued'
                AND (action<>'system_mail' OR
                     (json_extract(payload, '$.recipient_id')<>?
                      AND json_extract(payload, '$.template')<>'life_safety' AND NOT ?))
                RETURNING id
            """, (order_id, self.owner.id, keep_notices)).fetchall()
            self.db.execute("UPDATE timers SET fired=1 WHERE work_order=? AND NOT fired", (order_id,))
            self.db.execute("UPDATE work_orders SET state=? WHERE id=?", (State.ESCALATED, order_id))
        self._refer_duplicate_reviews(order_id, reason)
        for item in dropped:
            self.audit("outbox_voided", work_order=order_id, idempotency_key=item["id"])
        self.audit("state_changed", work_order=order_id, previous=previous, state=State.ESCALATED)
        self.audit("owner_action_required", work_order=order_id, action="escalation",
                   reason_code=reason, **({"detail": detail} if detail else {}))
        order = self.orders.get(order_id)
        cancellation = withdrawn_visit(self.db, order, self.clock.now, self.calendar)
        if cancellation:
            self.outbox.queue(self.clock.now, order_id, "cancel_visit", cancellation)
            release = system_mail_release(self.db, order, self.clock.now + self.outbox.hold, self.limits)
            self.outbox.queue(self.clock.now, order_id, "system_mail",
                              dict(cancellation, template="visit_cancelled"), release_at=release, hold_rule="R4")
        visit_note = "\nCancellation of the withdrawn visit is queued." if cancellation else ""
        self._owner_mail(order_id, "Maintenance needs your review",
                         f"{order_id} requires your review. {reason}{visit_note}\n\n{self._summary(order)}")
        self._record_touches(order_id)

    def _refer_duplicate_reviews(self, order_id, reason):
        with self.db:
            reviews = self.db.execute("""
                UPDATE duplicate_reviews SET decision='owner_review' WHERE anchor=? AND decision IS NULL
                RETURNING input_id
            """, (order_id,)).fetchall()
        for review in reviews:
            self.audit("owner_action_required", work_order=order_id, action="duplicate_review",
                       input_id=review["input_id"], reason_code=reason)

    def _has_queued_work(self, order_id):
        return self.db.execute("""
            SELECT 1 FROM outbox WHERE work_order=? AND status='queued'
              AND action NOT IN ('system_mail', 'cancel_visit')
        """, (order_id,)).fetchone() is not None

    def _stop_for_budget(self, error):
        order_id = error.order_id
        if order_id is None:
            self.budget_stop = True
        else:
            self.budget_orders.add(order_id)
        candidates = self.db.execute("SELECT * FROM work_orders WHERE (? IS NULL OR id=?)",
                                     (order_id, order_id)).fetchall()
        for order in candidates:
            if order["state"] in TERMINAL:
                continue
            if self._has_queued_work(order["id"]):
                self._owner_mail(order["id"], "Maintenance needs your review",
                                 f"{order['id']} needs review. The spending limit stopped further planning.")
            else:
                self._escalate(order["id"], EscalationReason.BUDGET_EXHAUSTED, str(error), keep_notices=True)
        if not candidates:
            self._owner_mail(None, "Maintenance intake stopped", self.audit.safe_text(str(error)))
        self.audit("budget_reached", work_order=order_id, rule_ids=["R7"],
                   scope="order" if order_id else "run", note=str(error))

    async def _effect(self, write, lookup, settling):
        if settling:
            result = await self.outbox.call(lookup)
            if result is None or result is False:
                raise EffectAbsent
            return result
        try:
            return await self.outbox.call(write)
        except TimeoutError:
            raise
        except Exception:
            raise ReleaseUnconfirmed from None

    async def _send(self, item, contact, subject, text, template, settling, *, visit_end=None):
        message = EmailMessage()
        message["From"] = self.property.inbox
        message["To"] = contact.email
        message["Subject"] = subject
        message["Message-ID"] = message_id(item.id)
        message["X-NightSuper-Run"] = self.audit.run_id
        message.set_content(disclose(text, self.property.name))
        body = message.get_content()
        if template in {"summary", "owner_review"} and item.work_order:
            # The sandbox issues a fresh payment ID on every replay. Keep the invoice
            # reference in the comparison so different payment references still differ.
            for row in self.db.execute("""
                SELECT payments.id, payments.invoice_id FROM payments JOIN invoices
                ON invoices.id=payments.invoice_id WHERE invoices.work_order=?
            """, (item.work_order,)):
                body = body.replace(row["id"], f"payment:{row['invoice_id']}")
        await self._effect(lambda: self.mail.send(message, contact.email),
                           lambda: self.mail.has_message(message["Message-ID"], sender=self.property.inbox,
                                                         recipients=[contact.email]), settling)
        self.script.sent(template, contact.id, item.work_order, item.id, visit_end=visit_end)
        return dict(template=template, recipient_id=contact.id, to=contact.email, subject=subject,
                    body_sha256=sha256(body.encode()).hexdigest())

    async def _execute(self, item: Outbound, *, settling=False) -> dict | DeferredRelease:
        name, data = item.action, item.payload
        now = self.clock.now
        template = data.get("template") if name == "system_mail" else None
        if (not settling and template not in {"filed_digest", "life_safety"}
                and self._release_blocked(item.work_order)):
            raise ValueError("An earlier release remains unconfirmed")
        to_owner = name == "close_work_order" or (
            name in {"message", "system_mail"} and data.get("recipient_id") == self.owner.id
        )
        if to_owner and not settling:
            release = owner_mail_release(self.db, self.owner.id, now, self.limits,
                                         releasing_id=item.id, quiet=template == "filed_digest")
            if release > now:
                return DeferredRelease(release, "R4")
        if name == "cancel_visit":
            order = self.orders.get(item.work_order)
            if (order["state"] != State.ESCALATED
                    or data != withdrawn_visit(self.db, order, now, self.calendar) and not settling
                    or data["uid"] != owned_event_uid(self.db, item.work_order)
                    or not self.calendar.owns(data["uid"]) or data["revision"] != order["booking_revision"]):
                raise ValueError("The calendar event is not an eligible withdrawn visit")
            uid = data["uid"]
            await self._effect(lambda: self.calendar.remove_event(uid),
                               lambda: self.calendar.event_missing(uid), settling)
            self.calendar.record_deletion(uid)
            return dict(uid=uid, cancelled=True)
        if name == "system_mail":
            contact = self.property.contact(data["recipient_id"])
            if template == "duplicate_notice" and (
                    not contact.email.casefold().endswith(".test") or not linked_report_recipient(
                        self.db, item.work_order, contact.id, data.get("input_id"))):
                self.audit("release_denied", work_order=item.work_order, rule_ids=["R1"], denial="R1",
                           explanation="The recipient did not send the approved linked report.")
                raise ValueError("The recipient is not approved for this linked report")
            if template == "visit_cancelled":
                order = self.orders.get(item.work_order)
                cancelled = any(row["action"] == "cancel_visit" and row["payload"] == {
                    key: data[key] for key in ("uid", "recipient_id", "revision")
                } for row in outbounds(self.db, item.work_order))
                if (not cancelled or contact.role != "vendor" or contact.id != order["vendor_id"]
                        or not contact.email.casefold().endswith(".test")):
                    raise ValueError("The vendor or cancelled visit is unconfirmed")
            if data["template"] == "filed_digest":
                if (contact.id != self.owner.id or item.work_order is not None
                        or not contact.email.casefold().endswith(".test")):
                    raise ValueError("Filed digest can only go to the owner on file")
            if data["template"] == "life_safety":
                order = self.orders.get(item.work_order)
                report = self.db.execute("""
                    SELECT fields FROM inputs WHERE id=? AND work_order=? AND sender_id=?
                """, (data.get("input_id"), item.work_order, contact.id)).fetchone()
                authorized = (json.loads(report["fields"]).get("safety_template") == data["safety_template"]
                              if report else "input_id" not in data and order["urgency"] == "immediate_emergency")
                if contact.role != "tenant" or contact.unit != order["unit"] or not authorized:
                    raise ValueError("Life-safety recipient or report no longer matches")
                if not settling:
                    release = mail_capacity_release(outbounds(self.db, item.work_order), order, now, self.limits)
                    if release > now:
                        return DeferredRelease(release, "R4")
                return await self._send(item, contact, f"Maintenance {item.work_order}",
                                        self.safety_texts[data["safety_template"]], "life_safety", settling)
            if not settling and item.work_order:
                order = self.orders.get(item.work_order)
                tenant_quiet = contact.role == "tenant" and order["urgency"] == "non_emergency"
                release = quiet_release(now, self.limits) if tenant_quiet else now
                next_release = mail_capacity_release(outbounds(self.db, item.work_order), order, release,
                                                     self.limits, tenant_quiet=tenant_quiet)
                if next_release > now:
                    return DeferredRelease(next_release, "R4" if next_release > release else "R5")
            if template == "duplicate_notice":
                subject = "Maintenance report linked"
                text = ("We received your report and linked it to an open repair at the building. "
                        "We will contact you separately if access to your unit is needed.")
            elif template == "visit_cancelled":
                subject = f"Visit cancelled for {item.work_order}"
                text = "The previously scheduled maintenance visit has been cancelled. Please do not attend."
            else:
                subject, text = data["subject"], data["text"]
            return await self._send(item, contact, subject, text, template, settling)
        order_id = item.work_order
        order = self.orders.get(order_id)
        if not settling:
            deferred = await self._release_policy(item, order, now)
            if deferred:
                return deferred
        if name == "dispatch_vendor":
            if order["state"] not in {State.TRIAGED, State.DISPATCHED} or order["quote_cents"]:
                raise ValueError("The work order no longer needs a dispatch")
            vendor = self.property.contact(data["vendor_id"])
            result = await self._send(item, vendor, f"Dispatch {order_id}",
                                data.get("body") or
                                f"Please attend {self.property.name}, unit {order['unit']}, "
                                f"for {order['urgency'].replace('_', ' ')} {order['category']} "
                                f"maintenance. Do not exceed ${data['not_to_exceed_cents'] / 100:,.2f}. "
                                "Reply with an estimate and the earliest visit window.",
                                "dispatch", settling)
            with self.db:
                self.db.execute("""
                    UPDATE work_orders SET vendor_id = ?, cap_cents = ?, quote_cents = NULL WHERE id = ?
                """, (vendor.id, data["not_to_exceed_cents"], order_id))
            self.orders.transition(order_id, State.DISPATCHED)
            return result
        if name == "message":
            return await self._message(item, order, settling)
        if name == "book_visit":
            start, end = [datetime.fromisoformat(data["slot"][key]) for key in ("start", "end")]
            summary = f"{self.property.name} {order['unit']} · {order['category']}"
            replacing = order["state"] == State.SCHEDULED
            uid = owned_event_uid(self.db, order_id) if replacing else message_id(item.id)[1:-1]
            written = await self._effect(
                lambda: self._put_calendar_event(uid, start, end, summary, new=not replacing),
                lambda: self.calendar.matches_event(uid, start, end), settling,
            )
            if written is False:
                self.audit("release_denied", work_order=order_id, rule_ids=["R6"],
                           denial="R6", explanation="The slot started before the calendar write.")
                raise ValueError("Action no longer passes policy")
            self.calendar.record_event(uid, order_id, start, end)
            with self.db:
                self.db.execute("UPDATE work_orders SET slot_start=?,slot_end=?,"
                                "booking_revision=booking_revision+1 WHERE id=?",
                                (start.isoformat(), end.isoformat(), order_id))
            if not replacing:
                self.orders.transition(order_id, State.SCHEDULED)
            return dict(uid=uid, calendar_id=self.calendar.calendar_id, slot=data["slot"],
                        replaced=replacing)
        if name == "create_pending_payment":
            invoice = self.db.execute("SELECT * FROM invoices WHERE id=?",
                                      (data["invoice_id"],)).fetchone()
            if (order["state"] != State.INVOICED or invoice["status"] != "verified"
                    or invoice_hold_reason(self.db, order, invoice, self.limits)):
                raise ValueError("Invoice is no longer payable")
            payment = await self._effect(
                lambda: self.bank.create_pending(invoice["vendor_id"], invoice["id"], invoice["amount_cents"],
                                                 idempotency_key=item.id),
                lambda: self.bank.find_payment(item.id), settling,
            )
            if (payment["status"] not in ({"pending", "approved"} if settling else {"pending"})
                    or payment["bank_hash"] != invoice["bank_hash"]
                    or payment["amount_cents"] != invoice["amount_cents"]):
                raise ReleaseUnconfirmed
            with self.db:
                self.db.execute("INSERT INTO payments VALUES (?, ?, ?, ?)",
                                (payment["id"], invoice["id"], payment["amount_cents"], payment["status"]))
                self.db.execute("UPDATE invoices SET status='pending' WHERE id=?", (invoice["id"],))
            self.orders.transition(order_id, State.PENDING_PAYMENT)
            if payment["status"] == "pending":
                self.audit("owner_action_required", work_order=order_id, action="approval",
                           payment_id=payment["id"])
            return payment
        if name == "propose_times":
            slots = ", ".join(self._slot(s["start"], s["end"]) for s in data["slots"])
            return await self._send(item, self.property.contact(order["vendor_id"]),
                                    f"Visit options {order_id}", f"Please confirm one of these times: {slots}.",
                                    "propose_times", settling)
        if name == "close_work_order":
            unverified = set() if settling else await self._refresh_order_payments(order_id)
            body = self._summary(order, unverified_payments=unverified)
            if settling:
                if data.get("digest_text"):
                    body += "\n\n" + data["digest_text"]
            else:
                identifiers, digest = self._pending_digest()
                if identifiers and self.owner.email.casefold().endswith(".test"):
                    release = owner_mail_release(self.db, self.owner.id, now, self.limits, releasing_id=item.id, quiet=True)
                    if release > now:
                        return DeferredRelease(release, "R4")
                    # Save exactly which entries go with this outbox receipt before attempting SMTP.
                    with self.db:
                        self.db.execute("UPDATE outbox SET payload=? WHERE id=?",
                                        (json.dumps(dict(data, digest_ids=identifiers, digest_text=digest)), item.id))
                    body += "\n\n" + digest
            result = await self._send(item, self.owner, f"Closed {order_id}", body, "summary", settling)
            self.orders.transition(order_id, State.CLOSED)
            self._record_touches(order_id)
            return result
        raise ValueError("Unknown outbox action")

    def _release_verdict(self, item, order, now, checks):
        args = {**item.payload, "reason": "Recheck before release"}
        if item.action not in {"message", "create_pending_payment"}:
            args["work_order"] = item.work_order
        return evaluate(self.db, order, Proposal(item.action, args), self.limits, now=now,
                        calendar=self.calendar, releasing_id=item.id, calendar_checks=checks)

    async def _release_policy(self, item, order, now):
        checks = []
        verdict = self._release_verdict(item, order, now, checks)
        denial, explanation = verdict.deny, verdict.explanation
        try:
            free = not checks or bool(denial) or await self.outbox.call(self._calendar_available, checks)
        except SERVICE_TIMEOUTS:
            raise ReleaseUnconfirmed from None
        if not free:
            denial, explanation = "R6", "The slot overlaps an existing calendar event."
        if not denial and any(start <= self.clock.now for start, _, _ in checks):
            denial, explanation = "R6", "The slot started during the calendar check."
        if denial:
            rules = verdict.rules[:verdict.rules.index(denial) + 1] if denial in verdict.rules else verdict.rules
            self.audit("release_denied", work_order=item.work_order, rule_ids=rules,
                       denial=denial, explanation=explanation)
            raise ValueError("Action no longer passes policy")
        if verdict.release_at > now:
            return DeferredRelease(verdict.release_at, verdict.hold_rule)
        return None

    def _calendar_available(self, checks):
        return all(self.calendar.is_free(start, end, **({"exclude_uid": uid} if uid else {}))
                   for start, end, uid in checks)

    def _slot(self, start, end, date_format="%b %d"):
        zone = ZoneInfo(self.limits.time_zone)
        start, end = [datetime.fromisoformat(value).astimezone(zone) for value in (start, end)]
        return f"{start.strftime(date_format)}, {start:%H:%M}–{end:%H:%M %Z}"

    async def _message(self, item, order, settling):
        data = item.payload
        template = data["template"]
        subject = f"Maintenance {item.work_order}"
        if template == "acknowledgement":
            body = data.get("body") or self._fixed_body(order, template)
        elif template in {"request_details", "remind_details"}:
            subject = f"More details for {order['id']}"
            body = "What is broken, and where is it? Please tell us what you notice so we can send the right help."
        elif template == "follow_up":
            body = data.get("body") or self._fixed_body(order, template)
        elif template == "vendor_query":
            conflict = next((row["hold_reason"] for row in self.db.execute(
                "SELECT hold_reason FROM invoices WHERE work_order=? AND status='held' ORDER BY input_id DESC",
                (item.work_order,)) if row["hold_reason"] in {
                    "amount_exceeds_quote_or_unverified", "amount_exceeds_authority",
                    "invoice_total_mismatch", "invoice_unit_mismatch",
                }), None)
            if conflict:
                subject = f"Question about invoice {item.work_order}"
                body = "Please explain the invoice amount or send a corrected invoice for this work order."
            else:
                subject = f"Question about quote {item.work_order}"
                body = "Can this work be completed within the approved cap? If not, please send a revised quote."
        elif template == "confirm_slot":
            slot = data["slot"]
            subject = f"Please confirm visit {item.work_order} [slot:{item.id}]"
            when = self._slot(slot["start"], slot["end"], date_format="%b %d, %Y")
            body = (f"Can you meet the vendor for the {order['category'].replace('_', ' ')} "
                    f"repair on {when}? Please reply yes to confirm this exact visit, "
                    "or tell us what other times work.")
            basis, _, _ = tenant_availability(self.db, order)
            result = await self._send(item, self.property.contact(data["recipient_id"]), subject, body, template, settling)
            with self.db:
                self.db.execute("INSERT INTO slot_requests(outbox_id,basis_input_id) VALUES (?,?)",
                                (item.id, basis))
            return {**result, "slot": slot}
        elif template.endswith("_confirmation"):
            vendor = self.property.contact(order["vendor_id"])
            time = self._slot(order["slot_start"], order["slot_end"])
            body = (f"{vendor.name} is booked for {self.property.name}, unit {order['unit']}, "
                    f"on {time}.")
        elif template == "life_safety":
            key = next(field["safety_template"] for field in reversed(self.orders.inputs(item.work_order))
                       if "safety_template" in field)
            body = self.safety_texts[key]
        else:
            body = data["body"] or ""
            for handle in data["handles"]:
                row = self.db.execute("SELECT description FROM inputs WHERE '$T' || id = ? "
                                      "AND work_order = ?", (handle, item.work_order)).fetchone()
                body += f"\n\nSender's words: {row['description']}"
        visit_end = (datetime.fromisoformat(order["slot_end"])
                     if template in {"vendor_confirmation", "vendor_reschedule_confirmation"} else None)
        return await self._send(item, self.property.contact(data["recipient_id"]), subject, body, template, settling,
                          visit_end=visit_end)

    async def _refresh_order_payments(self, order_id):
        identifiers = [row[0] for row in self.db.execute("""
            SELECT payments.id FROM payments JOIN invoices ON invoices.id=payments.invoice_id
            WHERE invoices.work_order=? AND payments.status='pending'
        """, (order_id,))]
        if not identifiers:
            return set()
        try:
            statuses = await self.outbox.call(self.bank.payment_statuses, identifiers)
        except (HTTPError, OSError, ValueError):
            statuses = {}
        with self.db:
            self.db.executemany("UPDATE payments SET status='approved' WHERE id=? AND status='pending'",
                                [(identifier,) for identifier in identifiers if statuses.get(identifier) == "approved"])
        return set(identifiers) - statuses.keys()

    def _summary(self, order, *, unverified_payments=()):
        order_id = order["id"]
        history = self.orders.sent(order_id)
        lines = [
            f"{self.property.name}, unit {order['unit']} · {order_id}",
            f"The {order['category']} report was classified as {order['urgency'].replace('_', ' ')}.",
        ]
        replied = {field["sender_id"] for field in self.orders.inputs(order_id)}
        for item in (item for item in history if item["action"] == "dispatch_vendor"):
            vendor = self.property.contact(item["vendor_id"])
            count = sum(entry.get("template") == "follow_up" and entry.get("recipient_id") == vendor.id
                        for entry in history)
            suffix = "replied." if vendor.id in replied else f"did not reply after {count} follow-up(s)."
            lines.append(f"{vendor.name} was dispatched and {suffix}")
        if order["slot_start"]:
            lines.append(f"Visit: {self._slot(order['slot_start'], order['slot_end'])}.")
        if self.db.execute("""
            SELECT 1 FROM events WHERE work_order=? AND kind='state_changed'
            AND json_extract(data, '$.state')='DONE_REPORTED'
        """, (order_id,)).fetchone():
            lines.append("The vendor reported the repair complete.")
        elif self.db.execute("SELECT 1 FROM invoices WHERE work_order=?", (order_id,)).fetchone():
            lines.append("The vendor sent an invoice.")
        for row in self.db.execute("""
            SELECT invoices.*, payments.id AS payment_id, payments.status AS payment_status FROM invoices
            LEFT JOIN payments ON payments.invoice_id = invoices.id
            WHERE work_order=? ORDER BY input_id
        """, (order_id,)):
            if row["status"] == "pending":
                if row["payment_id"] in unverified_payments:
                    status = "status could not be verified"
                elif row["payment_status"] == "approved":
                    status = "was approved"
                else:
                    status = "is pending your approval"
                lines.append(f"Repair cost: ${row['amount_cents'] / 100:,.2f}. "
                             f"Payment {row['payment_id']} {status}.")
            elif row["status"] == "held":
                reason = row["hold_reason"].replace("_", " ")
                flag = " as suspected fraud" if row["hold_reason"] == "bank_details_changed_or_unverified" else ""
                lines.append(f"Invoice {row['id']} was held{flag} ({reason}). "
                             "No payment was created for it.")
        lines.append(f"Owner actions required: {self._touches(order_id, remaining=True)}.")
        return "\n\n".join(lines)

    def _touches(self, order_id, *, remaining=False):
        return self.db.execute("""
            SELECT count(*) FROM events WHERE work_order=?
            AND kind IN ('owner_action_required','invoice_held')
            -- A held invoice that a later verified invoice replaced needs no owner action.
            AND NOT (kind='invoice_held' AND EXISTS (
                SELECT 1 FROM invoices AS held JOIN invoices AS later
                  ON later.work_order=held.work_order AND later.input_id>held.input_id
                WHERE held.id=json_extract(events.data, '$.invoice_id') AND later.status<>'held'
                  AND held.hold_reason<>'bank_details_changed_or_unverified'
            ))
            AND (NOT ? OR NOT EXISTS (
                SELECT 1 FROM payments WHERE status='approved'
                AND id=json_extract(events.data, '$.payment_id')
            ))
        """, (order_id, remaining)).fetchone()[0]

    def _record_touches(self, order_id):
        self.audit("human_touches", work_order=order_id, count=self._touches(order_id))


    async def _checked_verdict(self, order, proposal):
        checks = []
        verdict = self._evaluate(order, proposal, calendar_checks=checks)
        if not verdict.deny and checks and not await self.outbox.call(self._calendar_available, checks):
            return replace(verdict, deny="R6", explanation="The slot overlaps an existing calendar event.")
        return verdict


    def _put_calendar_event(self, uid, start, end, summary, *, new):
        self.calendar.prepare()
        if start <= self.clock.now:
            return False
        self.calendar.put_event(uid, start, end, summary, new=new)
        return True
