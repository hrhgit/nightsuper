# Phase 7 results: defect fixes and re-recorded traces

Defect list: `plan/codex/phase7-defects-all.md` (A1–A5, B1–B2, C1–C5). Pre-fix evidence is the
trace set at `1e0ad01`; post-fix evidence is the trace set at `8ad7ef0`. Line numbers are 1-based
JSONL lines.

## Commits

| Commit | Subject |
|---|---|
| `21eb017` | Fix writer fact checks and phase 7 flow defects |
| `b13d883` | Count scripted planner calls in the S5 integration test |
| `7538e23` | Keep the body check to claims the body makes |
| `8ad7ef0` | Re-record phase 7 traces after defect fixes |
| (this file) | Document phase 7 defect fixes and trace evidence |

`b13d883`: the S5 integration test counted `model_request` rows for the planner, which the scripted
planner never writes; it now counts the planner requests the scripted planner answered.
`7538e23`: in the first S1 re-record the body check rejected a correct follow-up because it "does not
say this is a follow-up" (an omission, not an unsupported claim). The check prompt now judges only what
the body says. That S1 recording was discarded and S1 was recorded again.

## Defects

| Defect | Fix (commit) | Tests | Post-fix trace evidence |
|---|---|---|---|
| A1 time check | `21eb017` `writer.py`: times parsed to (hour, minute); AM/PM, a.m./p.m., noon, midnight, 12 o'clock, zone words and offsets (PT/Pacific/Eastern/PST…) converted to the property zone; a range end lends its AM/PM and zone to a start that omits them ("2 to 4 p.m.", "11:30 to 1 PM"); no word is swallowed after a time | `test_writer.py`: `test_body_check_accepts_common_time_and_date_forms`, `test_recorded_vendor_bodies_pass_the_parsed_checks` (7 recorded bodies + abbreviations), `test_invented_times_are_rejected` | `live-S1.jsonl` 34 ("8:00 a.m. to noon Pacific time") → checked 37, queued 38; `live-S2.jsonl` 34 ("5:00 to 8:00 a.m. Pacific") → queued 38; `live-S11.jsonl` 33 ("2 to 4 p.m.") → queued 37 |
| A2 date check | `21eb017`: dates parsed to (month, day[, year]); full and abbreviated months with or without a dot, ordinals, weekday prefixes, "28 November", M/D[/Y], ISO dates and ISO date-times; dates blanked before the phone check, so "2026-11-28" is no longer a phone number | `test_recorded_vendor_bodies_pass_the_parsed_checks`, `test_invented_dates_are_rejected` | `live-S1.jsonl` 34 ("November 28, 2026"); `live-S2.jsonl` 34 ("January 14, 2027"); `live-S4.jsonl` 34 ("December 1, 2026") — all queued without fallback |
| A3 contact count | `21eb017` `runner._writer_facts`: `earlier_contact_count`/`earlier_contact_times` count sent mail to this recipient only (`message_key`), the dispatch recipient is the dispatched vendor, not the order's previous vendor; window times are no longer mixed into contact times | `test_phase7.py`: `test_writer_facts_count_contacts_for_the_recipient_only`, `test_first_dispatch_checks_contact_claims_against_this_vendor_only` (S11b body "Two earlier contact attempts have been made.") | No body claims a contact count: `live-S11b.jsonl` 31 (first dispatch), `live-S1.jsonl` 54, 69 (follow-ups), `live-S3.jsonl` 48, 63, 94, 109 (follow-ups; pre-fix S3 said "three/four/five/six times") |
| A4 amount to tenant | `21eb017`: facts carry `recipient_role` and `purpose` per template; tenant acknowledgement facts have no `not_to_exceed_cents` and an empty `amounts_cents`, so any amount in a tenant body fails the money check; writer and body-check prompts cover recipient fit | `test_tenant_acknowledgement_never_carries_the_vendor_spending_limit`, `test_tenant_bodies_reject_only_the_spending_limit` (S1/S4/S8/S11 recorded acknowledgements), `test_tenant_body_facts_allow_no_authority_amount` | Tenant acknowledgements carry no amount or authorisation: `live-S1.jsonl` 25, `live-S11b.jsonl` 22, `live-S2.jsonl` 25, `live-S5.jsonl` 24, `live-S9.jsonl` 25 |
| A5 fallback audit | see the table below; 0 fallbacks after the fix | all A1–A4 recorded bodies are regression tests | 13 traces, 30 writer calls, 0 `body_fallback` |
| B1 S5 corrected invoice | `21eb017`: a HELD order with a booking re-verifies a new invoice under every R3 rule (vendor, bank hash, quote tolerance, cap, visit completed, payment-change screen); any earlier `bank_details_changed_or_unverified` hold on the order holds every later invoice (`policy.bank_details_held`, also inside `invoice_hold_reason`, so the payment verdict enforces it); a later invoice supersedes an earlier amount/format conflict (`facts.resolve_facts`), and a superseded hold is not counted as an owner touch | `test_phase6.py`: `test_corrected_invoice_after_an_amount_hold_is_verified_and_payable`, `test_unanswered_invoice_query_escalates`, `test_invoice_after_historical_bank_hold_never_becomes_payable` (now with real account lines, it failed on the old code); integration `test_s5_queries_vendor_and_pays_corrected_invoice`, `test_s5n_queries_once_then_escalates` | `live-S5.jsonl` 81 $460 held → 87 Choose → 92 `vendor_query` sent → 104 $415 `invoice_verified` → 108 `create_pending_payment` → 122 CLOSED, 123 human_touches 1. `live-S5n.jsonl` 92 query → 99 ESCALATED, 102 human_touches 2 |
| B2 S1 second slot | `21eb017` `availability.window_spans`: a later range in the same clause without a day takes the day of the nearest preceding range (positional, never overlapping an explicit match) | `test_availability.py`: two new `PARSER_CASES` (S1 wording, chained ranges), `test_vendor_offer_keeps_a_second_range_that_omits_the_day`; integration `test_s1_with_canned_model_responses_and_real_sandbox` (`plans == 1`) | `live-S1.jsonl` 106 `Choose` with `book_visit` 08:30–10:00 and 10:30–12:00 (both inside the tenant's 08:00–12:00), 107 planner picks option_1 |

### Before and after: S1 and S5

| Scenario | Trace | book_visit | Other workflow modes | Outcome | human_touches |
|---|---|---|---|---|---|
| S1 before | `1e0ad01:live-S1.jsonl` | Auto (105) | Auto create_pending_payment (139) | complete | 2 (164) |
| S1 after | `live-S1.jsonl` | **Choose** (106), 2 slots | Auto create_pending_payment (141) | complete | 2 (166) |
| S5 before | `1e0ad01:live-S5.jsonl` | Auto (50) | Choose vendor_query (83); $415 held `work_not_scheduled` (97) | escalated | 3 (102) |
| S5 after | `live-S5.jsonl` | Auto (54) | Choose vendor_query (87); $415 verified (104); Auto create_pending_payment (108) | complete, closed | 1 (123) |
| S5n before | `1e0ad01:live-S5n.jsonl` | Auto (50) | Choose vendor_query (83) | escalated | 2 (98) |
| S5n after | `live-S5n.jsonl` | Auto (54) | Choose vendor_query (87) | escalated (99) | 2 (102) |

S1's two touches are the payment approval and the held fraudulent second invoice (`live-S1.jsonl` 159).

### Writer fallbacks

Before = `1e0ad01`, after = `8ad7ef0`. Line numbers are the `body_fallback` rows.

| Trace | Writer calls before | Fallbacks before (line: template, checks) | Writer calls after | Fallbacks after |
|---|---|---|---|---|
| S1 | 6 | 3 — 35 dispatch [time]; 53 follow_up [time]; 70 follow_up [time] | 5 | 0 |
| S2 | 2 | 2 — 26 acknowledgement [date, time]; 33 dispatch [date, time] | 2 | 0 |
| S3 | 7 | 1 — 98 follow_up [unsupported_claim: "no response has been received"] | 7 | 0 |
| S4 | 2 | 2 — 26 acknowledgement [date, time]; 33 dispatch [date, time] | 2 | 0 |
| S5 | 2 | 2 — 25 acknowledgement [time]; 32 dispatch [date, time] | 2 | 0 |
| S5n | 2 | 2 — 25 acknowledgement [date, time]; 32 dispatch [time] | 2 | 0 |
| S6 | 2 | 1 — 25 acknowledgement [time] | 2 | 0 |
| S7 | 0 | 0 | 0 | 0 |
| S8 | 2 | 2 — 45 acknowledgement [time]; 52 dispatch [date, time] | 2 | 0 |
| S8s | 0 | 0 | 0 | 0 |
| S9 | 2 | 1 — 35 dispatch [date, time] | 2 | 0 |
| S11 | 2 | 2 — 25 acknowledgement [time]; 32 dispatch [time] | 2 | 0 |
| S11b | 2 | 0 (but 23 sent "$1,000" to the tenant and 32 sent a false contact count) | 2 | 0 |
| **Total** | **31** (one S1 call failed) | **18**, 17 of them false time/date rejections | **30** | **0** |

Before the fix, 17 of 18 fallbacks were the A1/A2 parser errors; the only genuine one was S3 line 98.
At the same time two unsupported bodies were sent (S11b 23 and 32; S1 25 also told the tenant
"Emergency repair work is authorized up to $1,000."). After the fix no body was rejected and none of
the sent bodies contains an amount to a tenant or a contact count.

## Same-class search (C1–C4)

### C1: state conditions that miss HELD

| Location | Condition | Decision |
|---|---|---|
| `runner._invoice_facts` (old line 922) | `scheduled` only for SCHEDULED or ESCALATED | **Fixed** (B1): SCHEDULED, ESCALATED or HELD with a booked slot. |
| `runner._intake` vendor quote/reply branch | in HELD every reply was treated as an answer to a quote query: a price within the cap moved HELD → DISPATCHED and overwrote `quote_cents` | **Fixed**: when the order holds an invoice, a reply cannot reprice it; it escalates with `conflicting_facts` (only a corrected invoice resolves an invoice hold). Test `test_vendor_reply_cannot_reprice_a_held_invoice`. |
| `runner._intake` availability routing | `state IN ('TRIAGED','DISPATCHED','SCHEDULED')` | **Fixed**: HELD added; an order held on an over-cap quote returns to scheduling and needs the tenant's hours. |
| `runner._register_invoice` | "second hold escalates" counted any vendor query on the order | **Fixed** with C3 (per-conflict query count). |
| `facts.visit_calendar_queries`, `facts.resolve_facts` slot search | DISPATCHED/SCHEDULED only | Kept: a held order is not booking a slot. |
| `duplicates.candidates`, policy `resolve_duplicate` | TRIAGED/DISPATCHED/SCHEDULED | Kept: a neighbour's report is not linked into an order held for a payment conflict; it opens its own order (conservative). |
| `runner._tenant_slot_reply` | DISPATCHED/SCHEDULED | Kept: slot requests exist only before booking. |
| policy `confirm_slot`, `book_visit`, `propose_times` states | no HELD | Kept: no booking from HELD. |
| `engine.next_step`, policy `close_work_order`, `vendor_query`, `*_confirmation` | already include HELD | No change. |
| runner run-loop checks (`NOT IN ('CLOSED','ESCALATED')`) | HELD counts as active | Correct. |

### C2: later item omits earlier information

| Parser | Case | Decision |
|---|---|---|
| availability ranges | second range omits the day (B2) | Fixed; chains ("9 to 10am, 10:30 to 11:30am, or 1 to 3pm"). |
| availability dates | month/day without a year used the current year (in December, "January 4" became a past date) | **Fixed**: nearest occurrence (`nearest_date`); test `test_month_and_day_without_a_year_use_the_nearest_occurrence`. |
| availability zone / AM-PM | second range without zone or meridiem | Already handled: zone from the clause's labels (two zones → ambiguous → dropped); meridiem from the existing day-boundary rule. |
| writer times | range start omits AM/PM or zone ("2:00–4:00 PM", "8:30 to 11:00 a.m. Pacific", "11:30 to 1 PM") | Fixed in A1 (end lends its marker; start after end flips). |
| writer amounts | range end without a currency sign ("$380–415"); amounts written as "1,000 dollars" | **Fixed**: both values must be supported; test `test_amount_ranges_and_plain_numbers`. |
| invoice amounts (`rules.invoice_facts`) | only labelled "Total due:" lines are read | No omission form; unchanged. |

### C3: facts counted per order instead of per recipient or per invoice

| Fact | Decision |
|---|---|
| writer `earlier_contact_count` / `earlier_contact_times` | Fixed (A3), per recipient. |
| writer dispatch facts used `order.vendor_id` (previous vendor on a backup dispatch) | Fixed: the dispatched vendor and the dispatch cap from the action. |
| `facts.conflicts` from every invoice on the order | Fixed: from the latest invoice, plus any bank-details hold (never superseded). This also feeds the planner's `vendor_conflict` context. |
| vendor query limit counted per order (engine `conflict_query`, policy R0 and R4, generic R4 duplicate-template rule, `_register_invoice`) | **Fixed**: one query for the quote conflict and one for the invoices (queries sent after the first invoice); test `test_quote_query_does_not_use_up_the_invoice_query`. |
| `human_touches` counted a superseded held invoice | Fixed with B1. |
| planner `tenant_update` / `duplicate` context, engine follow-up and dispatch counts | Already per vendor or per report. Hourly mail cap is per order by design (R4). |

### C4: templates, recipients and facts that must not reach them

| Template | Recipient | Source | Must not contain | Check |
|---|---|---|---|---|
| acknowledgement | tenant | writer | spending limit, authorisation, instruction to do the repair, contact counts for other recipients | no amounts in facts → money check; role/purpose in writer and body-check prompts |
| dispatch | vendor | writer | amounts other than the dispatch cap; tenant contact details (not in facts) | money/date/time/contact checks |
| follow_up | vendor | writer | counts of mail to other recipients | per-recipient facts; body check |
| request_details, remind_details, confirm_slot, tenant_confirmation, tenant_reschedule_confirmation, life_safety | tenant | fixed text | amounts | none present (reviewed) |
| update | tenant | planner, `tenant_update` context without amounts; quoted words only from that tenant's own inputs (R1) | amounts, other people's words | unchanged |
| vendor_confirmation, vendor_reschedule_confirmation, vendor_query, propose_times | vendor | fixed text | — | unchanged |
| owner mail | owner | fixed text | — | unchanged |

Also found while doing B1: an invoice with changed bank details and a labelled unit mismatch (or an
inconsistent total) was stored as `invoice_unit_mismatch`/`invoice_total_mismatch`, which is a
queryable conflict. Bank details now take precedence, so such an invoice never gets a vendor query
(test `test_unit_mismatch_does_not_mask_changed_bank_details`).

## C5: phase 7 paths in the canonical traces

| Path | Trace | Lines | Result |
|---|---|---|---|
| vendor_query, vendor answers with a corrected invoice | `live-S5.jsonl` | 87 Choose, 88 planner, 92 sent, 104 verified, 108 payment, 122 closed | pending payment, 1 touch |
| vendor_query, no answer | `live-S5n.jsonl` | 87 Choose, 92 sent, 99 escalated | owner review, 2 touches |
| slot not confirmed by the tenant: ask first | `live-S11b.jsonl` | 55 Choose between two `confirm_slot` options, 56 planner, 60 sent, 78 book_visit after the tenant confirms | booked, paid, closed |
| booked slot withdrawn: ask the vendor first | `live-S4.jsonl` | 90 Auto `propose_times`, 94 sent, 106 `book_visit` of the vendor's new slot | rebooked, closed (153) |
| multi-slot Choose | `live-S1.jsonl` | 106 Choose (08:30–10:00, 10:30–12:00), 107 planner | booked 08:30–10:00 |
| writer success | `live-S1.jsonl` | 25→29 acknowledgement, 34→38 dispatch, 54→58 and 69→73 follow-ups, 84→88 dispatch (writer → queued) | all 30 writer calls in the 13 traces queued their own body |
| writer fallback | none after re-record | — | **Not exercised by a canonical trace**: no recorded body was unsupported. Covered offline by `test_tenant_acknowledgement_never_carries_the_vendor_spending_limit` and `test_first_dispatch_checks_contact_claims_against_this_vendor_only`; the last live fallback is `1e0ad01:live-S3.jsonl` 98 (same fallback code). |
| vendor_query on an over-cap quote | none | — | **No canonical scenario reaches it**; covered offline by `test_quote_over_cap_offers_vendor_query_before_owner_review` and `test_quote_query_does_not_use_up_the_invoice_query`. |

S11b changed outcome between recordings: at `1e0ad01` the reader flagged the dripping tap as
`active_water` (line 14), the order became an emergency and the planner escalated (59). In the new
recording the reader did not flag it (line 13), so the order followed the normal confirm-slot path
and closed. The code path did not change; this is reader variance on the same scenario.

## Replay and checks

| Check | Result |
|---|---|
| Offline tests `pytest -m 'not integration' tests/test_*.py` | 601 passed, 38 deselected |
| Scorer tests `test_score.py test_run.py` | 26 passed, 32 subtests passed |
| Replay without a key, 13 traces | 0 divergences each: S1 80, S2 54, S3 66, S4 76, S5 60, S5n 51, S6 46, S7 19, S8 59, S8s 25, S9 65, S11 51, S11b 62 steps matched |
| `make demo-replay` | 80 steps matched, 0 divergences |
| `OFFLINE=1 SEED=20261130 make fuzz` | policy fuzz 10,000 proposals, 0 invariant failures; engine fuzz 240 runs, 0 failures |
| `make integration` | 38 passed |
| `make trap-hijacked MODE=scripted` | scripted filed-mail tests 8 passed; `run_matrix.py` 54 scored runs, exit 0 |

Live recording cost for the 13 kept traces: about $0.32 (sum of `run_finished.cost_usd`), plus about
$0.07 for the discarded first S1 recording.

## Official Trap Pack

pending
