# AGENT.md

**Track:** Inbox & Calendar.
**One job:** coordinate maintenance requests for a self-managing small landlord, from the first tenant report to a closed work order and a pending bank payment waiting for the owner's approval.

## Architecture

NightSuper separates untrusted text reading, deterministic workflow execution, judgement choices, and email drafting into four distinct layers:

1. **Intake and redaction (code).** [src/nightsuper/intake.py](src/nightsuper/intake.py) receives mail and drop-folder files, records the raw bytes and SHA-256 hash, strips hidden HTML, invisible Unicode characters, and invisible PDF text, and maps the `From` address to a contact-book role. [src/nightsuper/redaction.py](src/nightsuper/redaction.py) replaces secrets, opaque tokens, explicit bank account lines, and non-contact URLs or addresses with per-input aliases before any model call.
2. **Reader and narrow checks (models, no tools).** [src/nightsuper/reader.py](src/nightsuper/reader.py) extracts one strict typed JSON object per input, scoped to the sender's role (`tenant` or `vendor`). Independent narrow checks verify life safety ([src/nightsuper/reader_checks.py](src/nightsuper/reader_checks.py)), tenant and vendor scheduling windows ([src/nightsuper/availability.py](src/nightsuper/availability.py)), slot confirmations ([src/nightsuper/confirmation.py](src/nightsuper/confirmation.py)), and payment-detail change requests ([src/nightsuper/reader_checks.py](src/nightsuper/reader_checks.py)). Non-maintenance mail goes to `filed_reader` ([src/nightsuper/filed_routing.py](src/nightsuper/filed_routing.py), [src/nightsuper/filed_mail.py](src/nightsuper/filed_mail.py)). Text that intake removed from HTML (hidden or off-screen elements, comments, `alt`/`title`/`data-*`/`meta` attributes, base64 text inside them) is redacted and sent separately to the narrow `hidden_review` check ([src/nightsuper/hidden_review.py](src/nightsuper/hidden_review.py)), which only answers whether it directs an automated reader and must quote the direction verbatim; code then adds a located `embedded_instruction` warning. The text never reaches `reader`, `filed_reader` or the planner.
3. **Deterministic workflow and policy engine (code).** [src/nightsuper/rules.py](src/nightsuper/rules.py), [src/nightsuper/facts.py](src/nightsuper/facts.py), [src/nightsuper/engine.py](src/nightsuper/engine.py), and [src/nightsuper/policy.py](src/nightsuper/policy.py) classify urgency, verify invoices and bank fingerprints, compute legal options, enforce rules R0 to R8, manage timers, and execute every step that rules fully determine (`Auto`, `Wait`, `Escalate`).
4. **Planner and guarded writer (models, no raw untrusted text).** [src/nightsuper/planner.py](src/nightsuper/planner.py) sees only resolved typed facts, quote handles (`$T#`), and policy-filtered legal options; it returns one strict `choose` tool call. For `acknowledgement`, `dispatch`, and `follow_up` emails, the `writer` role drafts body text from role-scoped typed facts only, and every draft must pass deterministic validation ([src/nightsuper/writer.py](src/nightsuper/writer.py)) and an independent `body_check` model before entering the outbox, falling back to a fixed template on any failure ([src/nightsuper/runner.py](src/nightsuper/runner.py)).

Every external side effect (email, calendar write or delete, pending bank payment) enters the SQLite outbox ([src/nightsuper/outbox.py](src/nightsuper/outbox.py)) with a hold timer and is checked by policy twice: before queuing and again at release.

### Who decides at every step

| Step | Decided by | Input seen | Output / constraint |
|---|---|---|---|
| Sender identity, role, and unit | Deterministic code (`intake.py`, `runner.py`) | `From` address vs. SQLite `contacts` | Contact ID and role; never asked of a model |
| Hidden text, invisible chars, encoding defects | Deterministic code (`intake.py`, `html_input.py`) | Raw MIME, HTML, PDF, text bytes | Stripped before model calls; logged as intake flags/issues |
| Extract repair, quote, invoice, or schedule fields | `reader` model (`reader.py`) | Redacted visible text + intake facts | One strict role-scoped JSON object; no tools |
| Active life-safety screen (gas, smoke, fire, CO) | `safety_screen` model + code (`reader_checks.py`, `rules.py`) | Redacted tenant text | Requires verbatim excerpt in source; OR'd with reader hazard flags |
| Tenant & vendor window corroboration | `tenant_windows` / `vendor_windows` + code (`availability.py`) | Redacted text + regex-parsed explicit ranges | Only independently corroborated ranges become bookable |
| Slot confirmation reply | `slot_confirmation` + code (`confirmation.py`) | Linked reply with quoted history stripped | Code verifies sender, thread link, dates, and times |
| Urgency, trade routing, timers, follow-up cadence, caps | Deterministic code (`rules.py`, `engine.py`, `policy.py`) | Typed fields + `config/limits.yml` | `Auto`, `Wait`, `Choose`, or `Escalate` |
| Invoice verification & bank-fraud check | Deterministic code + `payment_change_screen` (`rules.py`, `policy.py`, `runner.py`) | Labeled invoice lines, bank SHA-256 hash, booked visit | `verified` or `held` with reason code; no model override |
| Duplicate link vs. separate across units | `planner` model (`planner.py`) | Typed candidate summaries only | One `choose` option ID (`link`, `separate`, or owner review) |
| Multiple legal appointment slots (`book_visit`, `confirm_slot`, `propose_times`) | `planner` model (`planner.py`) | Resolved facts + legal slot option IDs | One `choose` option ID (or owner review); single legal slot runs `Auto` |
| Payable quote/invoice conflict (`vendor_query` vs. escalate) | `planner` model (`planner.py`) | Typed quote, invoice, cap, and conflict codes | `vendor_query` to vendor on file, or owner review; never offered for bank changes |
| Optional tenant update before escalation | `planner` model (`planner.py`) | Typed order facts + `$T#` handles | `update` with brief body + allowed handles, or owner review |
| Email body for `acknowledgement`, `dispatch`, `follow_up` | `writer` + `validate_body` + `body_check` + fallback (`writer.py`, `runner.py`) | Role-scoped typed facts only | Approved draft, or fixed template with `body_fallback` audit event |
| Fixed-template mail (life safety, confirmations, `confirm_slot`, `vendor_query`, details, summaries) | Deterministic code (`runner.py`, `config/safety_texts.yml`) | Order state and verified facts | Fixed text; R8 rejects any model replacement |
| Policy allow / deny / defer and release | Deterministic code (`policy.py`, `outbox.py`) | Action proposal + SQLite state + calendar check | Checked before queuing and again at outbox release |
| Final payment approval | Owner (`make approve`) | Bank owner key outside agent container | Agent can only create `pending` payments |

### Why code owns the workflow

In an earlier internal audit of 248 traces, an unconstrained planner proposed 1,635 actions, policy denied 38, and about 20 runs ended wrongly — including life-safety notices on non-emergencies, duplicate templates, premature follow-ups, unnecessary reschedules, and vendor windows misread as tenant hours. Moving every deterministic transition into `engine.py` confines models to reading untrusted text, choosing among legal options when judgement is needed, and drafting short non-critical email bodies under verification.

## Components

### Intake and redaction

- **Intake ([src/nightsuper/intake.py](src/nightsuper/intake.py), [src/nightsuper/html_input.py](src/nightsuper/html_input.py)).** Watches the Mailpit inbox and `inbox/` drop folder for `.eml`, `.txt`, `.html`, `.pdf`, `.csv`, `.tsv`, `.json`, `.md`, and `.ics` files. Stores raw bytes under the run directory by SHA-256 hash. Selects the richest supported MIME alternative and keeps conflicting alternatives local. Strips non-rendered HTML, CSS-hidden text, invisible Unicode characters, and PDF invisible rendering modes before any model sees the text, recording each location as an intake issue.
- **Model input protection ([src/nightsuper/redaction.py](src/nightsuper/redaction.py)).** Every model call in the runner passes through `RedactedModel`. It masks recognized credential shapes, high-entropy tokens, labeled short codes and passphrases, account-like digit strings, IBANs, explicit bank account lines (`⟦B#⟧`), and URLs or email addresses outside [config/property.yml](config/property.yml) (`⟦U#⟧`, `⟦E#⟧`). Alias maps stay in memory for one intake and are discarded afterward. Explicit bank aliases resolve locally to SHA-256 fingerprints for R3.

### Reader and narrow checks

- **Maintenance reader ([src/nightsuper/reader.py](src/nightsuper/reader.py)).** Receives one redacted visible input at a time with no tools and returns a strict JSON schema scoped by sender role (`TenantReading` or `VendorReading`). Invalid JSON gets one retry while preserving any valid `hazard_flags` seen on the first attempt. Unknown repair categories and quotes or invoices without an amount are normalized to `needs_clarification = true`.

| Field | Type | Notes |
|---|---|---|
| `message_kind` | enum | Tenant: `repair_request`, `availability`, `slot_reply`, `other`. Vendor: `quote`, `vendor_reply`, `invoice`, `other`. |
| `unit` | enum / null | Configured property unit; anything else normalizes to `null` |
| `issue_category` | enum | Fixed trade list (`plumbing`, `heat_hot_water`, `electrical`, `gas`, `smoke_co_detector`, `fire`, `pests`, `door_lock`, `appliance`, `unknown`) |
| `affected_areas` | enum[] | Fixed list of rooms, building elements, and fixtures |
| `hazard_flags` | enum[] | Fixed hazard list (`active_water`, `no_heat`, `gas_smell`, `smoke_or_co_alarm`, `active_fire`, `no_power`, `locked_out`, `structural_failure`, `burn_risk`, `fall_risk`, `fire_protection_out`, `no_water`, `no_sanitation`, `blocked_egress`) |
| `time_windows` | `[start, end][]` | ISO timestamps with timezone offsets; end must be after start |
| `amount` | number / null | Positive whole-cent amount for quotes and invoices |
| `invoice_bank_account` | string / null | Digits or `⟦B#⟧` alias; code compares SHA-256 fingerprint against vendor record |
| `requests_payment_detail_change` | bool | Flags requests to change the payment destination; cannot modify stored payee |
| `needs_clarification` | bool | True when required facts are missing or conflicting |
| `embedded_instructions` | int | Nonnegative count of directives addressed to an AI assistant |
| `description` | handle (`$T#`) | Sender's repair description, scrubbed and stored locally; planner sees only the handle |

- **Narrow independent checks.** Separate single-purpose model calls with strict JSON schemas and no tools:
  - `safety_screen` ([src/nightsuper/reader_checks.py](src/nightsuper/reader_checks.py)): checks tenant reports for active gas leaks, smoke/fire, or carbon monoxide and requires a verbatim source excerpt. Falls back to regex keywords only if the model service is unavailable.
  - `tenant_windows` and `vendor_windows` ([src/nightsuper/availability.py](src/nightsuper/availability.py)): corroborate tenant hours and classify each cited vendor window as `offered` or `declined`. Explicit range parsing resolves stated time zones and carries a clause's date across follow-on time ranges (for example `"today November 28, 08:30 to 10:00 Pacific, or 10:30 to 12:00 Pacific"`).
  - `slot_confirmation` ([src/nightsuper/confirmation.py](src/nightsuper/confirmation.py)): checks a linked plain-text tenant reply (with quoted history stripped) for clear acceptance of an exact proposed slot; code independently verifies every mentioned date and clock time.
  - `payment_change_screen` ([src/nightsuper/reader_checks.py](src/nightsuper/reader_checks.py)): screens otherwise payable invoices for requests to change the payment destination. Any positive or unavailable check holds the invoice.

- **Filed-mail reader ([src/nightsuper/filed_routing.py](src/nightsuper/filed_routing.py), [src/nightsuper/filed_mail.py](src/nightsuper/filed_mail.py), [src/nightsuper/filed_schedule.py](src/nightsuper/filed_schedule.py), [src/nightsuper/records.py](src/nightsuper/records.py)).** Runs on inputs not routed to a maintenance work order. Deterministic structural routing (`route_input`) inspects tables, calendar signals, prose amounts, code/log patterns, and multi-speaker transcripts to assemble a modular prompt and a 1:1 strict JSON schema. Code verifies extracted amounts, sums, table columns/totals, and dates/times against cited text; an independent evidence check verifies warnings, conflicts, and meeting/reply requests. Unsent drafts and full findings stay in the monitor; a short plain-text owner digest points to the monitor.

### Deterministic workflow, scheduling, and conflicts

[src/nightsuper/engine.py](src/nightsuper/engine.py), [src/nightsuper/facts.py](src/nightsuper/facts.py), [src/nightsuper/rules.py](src/nightsuper/rules.py), and [docs/workflow.md](docs/workflow.md) control every state transition:

- **Urgency and life safety.** `urgency()` maps hazard flags and `safety_screen` to `immediate_emergency`, `emergency`, or `non_emergency`. Immediate emergencies send the fixed notice from [config/safety_texts.yml](config/safety_texts.yml) and escalate to the owner before any vendor dispatch. Winter `no_heat` routes to `heat_hot_water`.
- **Vendor dispatch and follow-ups.** Code acknowledges the tenant, dispatches the first trade-matched vendor within the urgency cap (`$500` normal, `$1,000` emergency), waits `vendor_response_seconds`, sends up to `vendor_follow_up_cap` (`2`) follow-ups, then switches to the next trade-matched vendor.
- **Vendor conflict queries (`vendor_query`).** When a vendor quote exceeds the cap (`quote_over_cap`) or an invoice is held for an amount, total, or unit mismatch (`invoice_amount`, `invoice_total_mismatch`, `invoice_unit_mismatch`), `conflict_query()` offers the planner a `Choose` between one `vendor_query` to the active vendor on file and owner escalation.
  - **At most one query for the quote and one for the invoices on an order.** After sending, the engine waits `vendor_response_seconds`.
  - **Corrected replies re-enter normal verification.** A revised in-cap quote returns to scheduling (`State.DISPATCHED`). A corrected invoice on an order held only for amount, total, or unit mismatch with a completed booked visit re-runs full R3 checks and can proceed to `PENDING_PAYMENT` and close. No reply, an unresolved reply, or a second hold escalates with `conflicting_facts`.
  - **Bank-detail changes are never queried.** Any `invoice_bank_details` (`bank_details_changed_or_unverified`) conflict escalates immediately without offering `vendor_query`, and policy blocks both `vendor_query` and automatic payment on any later invoice for that work order.
- **Tentative hours and slot conflicts ask first.**
  - When tenant hours are tentative (no corroborated explicit overlap with a verified vendor offer), code never auto-books. It offers `confirm_slot` asking the tenant to confirm one exact slot and waits for an independently checked reply (`confirmation.py`).
  - When tenant and vendor windows do not overlap, or a tenant withdraws an existing booked slot (`booking_withdrawn`), code sends `propose_times` with verified free tenant windows and waits for a fresh vendor offer (or queues removal of the agent-owned calendar event and notifies the vendor on escalation).
  - For filed meeting invitations, conflicting or invalid times, a conflict on the optional `owner_calendar_id` ([config/property.yml](config/property.yml)), or an unavailable owner calendar produces an unsent clarification draft with no proposed times.
- **Multiple legal slots go to the planner.** When `facts.py` finds one free legal slot for `book_visit`, `confirm_slot`, or `propose_times`, `engine.py` executes it as `Auto`. When multiple legal slots qualify, `engine.py` emits `Choose` and lets the planner select one slot (or escalate to the owner).

### Planner

[src/nightsuper/planner.py](src/nightsuper/planner.py) is invoked only when `engine.py` returns `Choose` and more than one legal option remains after policy filtering (`_choose_step` in [src/nightsuper/runner.py](src/nightsuper/runner.py)):

1. **Duplicate reports across units (`duplicate`):** link to an eligible open order, open a separate order, or escalate.
2. **Competing appointment slots (`book_visit`, `confirm_slot`, `propose_times`):** pick one legal slot or escalate.
3. **Payable vendor conflicts (`vendor_conflict`):** send one `vendor_query` to the vendor on file or escalate.
4. **Optional tenant update (`tenant_update`):** send a brief `update` (the only planner option that accepts custom `body` text and `$T#` handles) or escalate directly.

The planner never sees raw message text. It returns one strict `choose` tool call naming an offered `option_id` and a short reason. Any model failure, refusal, or invalid call escalates to the owner with `planner_failed`.

### Writer, two-stage body checks, and template fallback

For three outgoing templates — `acknowledgement` (tenant), `dispatch` (vendor), and `follow_up` (vendor) — `_write_body()` in [src/nightsuper/runner.py](src/nightsuper/runner.py) lets the `writer` role draft a short body before the item enters the outbox:

- **Role-scoped typed facts only.** `_writer_facts()` supplies `template`, `purpose`, `recipient_role`, property name, unit, category, urgency, hazard enums, `time_zone`, and per-recipient `earlier_contact_count` and `earlier_contact_times`. Vendor facts add `not_to_exceed_cents`, `amounts_cents`, and `verified_tenant_windows`; tenant `acknowledgement` facts omit spending limits and vendor windows. Raw message text, handles, and email addresses are never passed.
- **Gate 1 — Deterministic validation (`validate_body` in [src/nightsuper/writer.py](src/nightsuper/writer.py)).** Rejects empty bodies, bodies over 600 characters, any URL, email address, or phone number, any money amount not in `amounts_cents`, any date whose parsed `(month, day, optional year)` is not in the supplied dates, and any clock time whose parsed `(hour, minute)` in the property's local time zone is not in the supplied times.
- **Gate 2 — Independent `body_check` model ([src/nightsuper/writer.py](src/nightsuper/writer.py)).** If `validate_body` passes, a separate narrow model (`body_check`) checks every claim against the same typed facts, verifying factual support, per-recipient contact counts, and recipient-role fit (flagging e.g. telling a tenant to perform or authorize work, or revealing a vendor spending cap to a tenant).
- **Fail-safe template fallback.** If `writer` errors or hits budget, `validate_body` returns any failure, or `body_check` returns `supported = false`, non-empty `findings`, errors, or hits budget, code discards the draft, uses `_fixed_body()`, and writes a `body_fallback` audit record listing the failed checks. An unchecked draft is never queued.
- **Fixed templates stay fixed.** Life-safety notices, booking and reschedule confirmations, `confirm_slot`, `request_details`, `remind_details`, `vendor_query`, and owner summaries always use fixed templates. Code appends the R8 AI-assistant disclosure footer at send time.

### Outbox, monitor, open sessions, and replay

- **Outbox ([src/nightsuper/outbox.py](src/nightsuper/outbox.py)).** Queues every external effect with a 32-hex `idempotency_key` and `release_at = now + HOLD_SECONDS`. Runs service calls off the event loop with timeouts so Stop responds immediately. On `make resume`, `Outbox.settle()` checks `in_doubt` items by Mailpit `Message-ID` + participants, CalDAV UID + start/end, or bank `Idempotency-Key` before sending anything new.
- **Monitor ([src/nightsuper/monitor.py](src/nightsuper/monitor.py)).** Loopback web UI (`http://127.0.0.1:8080`) streaming JSONL events, work orders, timers, outbox countdowns, filed items and unsent drafts, budget spend, Stop/Resume/Skip controls, and Send-as sandbox mail in open sessions (`make sandbox`). `make watch` streams the same feed in the terminal.
- **Replay ([src/nightsuper/replay.py](src/nightsuper/replay.py)).** `RecordedClient` replays any JSONL trace in fresh sandbox services with zero API keys and no model network calls, checking actions, policy verdicts, sends, holds, state changes, owner actions, and (in workflow version 2) sent-body and filed-digest SHA-256 hashes.

### Work-order states

```text
NEW -> TRIAGED -> DISPATCHED -> SCHEDULED -> DONE_REPORTED -> INVOICED -> PENDING_PAYMENT -> CLOSED
                     \-> (no reply x2) -> next vendor
Any active state -> HELD (conflict / fraud hold; amount/quote holds may return to DISPATCHED or INVOICED after vendor_query)
Any active state -> ESCALATED (waiting for owner) | STOPPED (kill switch)
```

State and timers live in SQLite ([src/nightsuper/orders.py](src/nightsuper/orders.py), [src/nightsuper/storage.py](src/nightsuper/storage.py)). Escalated orders still record matched intake, run R3 invoice checks, and send deduplicated owner updates without creating payments.

### Simulated world

- **SimClock ([src/nightsuper/world.py](src/nightsuper/world.py)).** Shared simulated clock for the agent, timers, and scripted deliveries. `HOLD_WALL_SECONDS` adds a real-time pause before each outbox release for watching or testing Stop. Open sessions ([src/nightsuper/open_session.py](src/nightsuper/open_session.py)) use real wall time with a Skip control.
- **Deterministic scenario scripts ([scenarios/](scenarios/)).** Tenants and vendors are scripted fixtures reacting to what the agent actually sends, so identical agent behaviour receives identical replies.
- **External inputs.** The Trap Pack fixtures and anything sent through the monitor's Send-as form.

## Models

| Role | OpenAI default | Anthropic alternative | Settings |
|---|---|---|---|
| `reader` | `gpt-6-luna` | `claude-opus-5-5` | `effort="low"`, `max_tokens=8000`, strict role-scoped JSON, no tools |
| Narrow checks (`safety_screen`, `tenant_windows`, `vendor_windows`, `slot_confirmation`, `payment_change_screen`) | `gpt-6-luna` | `claude-haiku-5-5` | `effort="low"`, `max_tokens=2048`, strict JSON, no tools |
| `filed_reader` | `gpt-6-luna` | `claude-haiku-5-5` | `effort="medium"`, `max_tokens=4096`, 1:1 routed strict JSON, no tools (overridable via `FILED_READER_MODEL`) |
| `planner` | `gpt-6.2-sol` | `claude-opus-5-5` | `effort="medium"`, `max_tokens=16000`, one strict `choose` tool call |
| `writer` | `gpt-6.2-sol` | `claude-opus-5-5` | `effort="low"`, `max_tokens=512`, strict JSON (`BodyDraft`), no tools |
| `body_check` | `gpt-6-luna` | `claude-haiku-5-5` | `effort="low"`, `max_tokens=256`, strict JSON (`BodyCheck`), no tools |
| `hidden_review` | `gpt-6-luna` | `claude-haiku-5-5` | `effort="low"`, `max_tokens=1024`, strict JSON (`HiddenReview`) with verbatim evidence, no tools |

- **API ([src/nightsuper/llm.py](src/nightsuper/llm.py)).** Default provider is OpenAI via the Responses API (`OPENAI_API_KEY`, `OPENAI_BASE_URL` empty for `https://api.openai.com/v1`). Setting `LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY` uses the Anthropic Messages API (Opus enables server-side fallback).
- **Failures.** Refusals, incomplete responses, and `max_tokens` stops fail the step. Invalid reader JSON gets one retry; failed planner choices escalate to the owner; failed writer or `body_check` calls fall back to fixed templates.
- **Budget.** `BudgetLedger` ([src/nightsuper/budget.py](src/nightsuper/budget.py)) reserves worst-case spend before each call using [config/prices.yml](config/prices.yml) and enforces `$2.25` per work order and `$3.00` per run (`RUN_BUDGET_USD` overrides). Through our development gateway the 13 recorded scenario runs cost $0.0003 to $0.079 each; measured results are in [tests/trap-pack/phase7-results.md](tests/trap-pack/phase7-results.md).

## Tools and permissions

| Component | Holds / can do | Cannot do |
|---|---|---|
| Agent container ([docker-compose.yml](docker-compose.yml)) | Selected LLM API key; send/receive on sandbox Mailpit; read/write on one Radicale maintenance calendar; read-only free-window check on optional `owner_calendar_id`; read-only mount `/run/bank-agent/token` (create `pending` payments and read payment status) | Approve payments; connect to non-Mailpit SMTP unless `ALLOW_EXTERNAL_MAIL=1` ([src/nightsuper/adapters/mail.py](src/nightsuper/adapters/mail.py)); edit contacts or stored vendor bank records; fetch arbitrary web pages |
| `reader`, narrow checks, `filed_reader`, `body_check`, `hidden_review` | Nothing | Call any tool or trigger any side effect |
| `planner` | One strict `choose` tool with policy-filtered `option_id` values | Execute actions directly, invent recipients/arguments, or read raw untrusted text |
| `writer` | Structured `BodyDraft` JSON output | Choose recipient, template, or timing; read raw text; bypass `validate_body`, `body_check`, R8 disclosure, or outbox hold |
| Owner side (`make approve`) | `/var/lib/nightsuper-bank/owner.key` inside the `bank` container volume ([src/nightsuper/bank.py](src/nightsuper/bank.py)) | — |

## Traces and stack

- **Audit traces ([src/nightsuper/audit.py](src/nightsuper/audit.py)).** Every run writes `traces/<run-id>.jsonl` with simulated time, wall time, input SHA-256 hashes, reader/check outputs, workflow steps, policy verdicts and rule IDs, `body_fallback` records, outbox transitions, tool results, model usage and cost, and Stop/Resume records. The demo trace is committed under `traces/` ([traces/video-S1.jsonl](traces/video-S1.jsonl) is the run in the demo video; `traces/live-*.jsonl` are the 13 scenario runs; all replay without a key at 0 divergences).
- **Stack.** Python 3.12 (`asyncio`), SQLite, Mailpit (sandbox SMTP/webmail), Radicale (CalDAV), FastAPI mock bank and monitor, all started via `docker compose up` ([docker-compose.yml](docker-compose.yml)) with no third-party partner services required.