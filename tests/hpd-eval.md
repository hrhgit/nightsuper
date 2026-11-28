# HPD urgency evaluation

## Frozen scoring

| Agent urgency | HPD label used for agreement |
|---|---|
| `immediate_emergency` | IMMEDIATE EMERGENCY |
| `emergency` | EMERGENCY |
| `non_emergency` | NON EMERGENCY |

Rows without a routed order go in an unrouted column. Reader failures have a separate column. Both stay in the agreement denominator. A below-emergency miss means HPD labelled it immediate and the agent routed it as non-emergency. Unrouted immediate cases will also be listed with any fallback action. Routing an immediate case as an ordinary emergency is counted separately. An over-escalation is a non-emergency HPD case routed to either emergency level.

## Method

- The fixed seed is `20261128`. Draws are weighted by the source count within each class, with at most four draws per combination across both splits. Each split has 35 immediate, 35 emergency, and 30 non-emergency cases. There are 78 combinations across the sample and 41 appear in both splits. The split holds out messages, with some overlap in the underlying combinations.
- The generator got only the three problem fields, a unit, and a time of day. Its output was frozen before scoring. The evaluator saw the frozen message, the unit and time, and ordinary intake facts. The per-case labels and scorer were outside both paid processes. Model requests contained no evaluation notes. The final report is excluded from the agent image.
- Each case uses a fresh SQLite database and the production intake, reader, urgency, and order-opening code. The fixture date is 2026-11-28 in the property's time zone. The reader emits categories and hazard flags, so “reader urgency” means applying the urgency table to those fields without the raw-text or seasonal checks. The results separately record the raw life-safety check, reader immediate flags, rules result, routed urgency, and category. The planner never runs. Intake notice intents are captured without mail, calendar, or bank adapters.
- To repeat against the frozen messages, run `make hpd-eval RUN=my-run`, then `python3 tests/hpd-eval/score.py score data/hpd-eval/my-run.jsonl`. Use `SPLIT=dev` or `SPLIT=held-out` for a single split.

## Decision frozen from dev

The dev baseline routed 23 of 35 HPD immediate cases below emergency. Case H030 described a ceiling actively falling. The general fix adds an emergency hazard flag for credible, active structural failure. The instruction excludes cosmetic deterioration. It uses existing emergency handling and leaves the separate immediate life-safety rules intact.

Steam line damage was classified inconsistently across H046, H052, and H093. HPD's plumbing column is not the correct trade for every property. The general fix asks the reader to classify the affected building system and the skill needed for repair. It removes the named S8 device from the prompt. S8 will be rerun once as a regression check.

Summer heating, a loose radiator without a reported active hazard, and HPD labels for the status of safety equipment will not be turned into automatic dispatch rules just to match the labels. No held-out output was inspected when choosing these changes.

## Results

All 400 evaluations made exactly one reader call each and routed an order. No calls were refused, truncated, or otherwise failed. Both evaluation rounds reported `codex/gpt-6-luna`. The per-case results are retained [before](hpd-eval/results/before.jsonl) and [after](hpd-eval/results/after.jsonl).

### Before · dev

Agreement **43/100 (43.0%)**.

| HPD label | Immediate | Emergency | Non-emergency | Unrouted | Failed |
|---|---:|---:|---:|---:|---:|
| IMMEDIATE EMERGENCY | 5 | 7 | 23 | 0 | 0 |
| EMERGENCY | 5 | 10 | 20 | 0 | 0 |
| NON EMERGENCY | 0 | 2 | 28 | 0 | 0 |


### Before · held-out

Agreement **43/100 (43.0%)**.

| HPD label | Immediate | Emergency | Non-emergency | Unrouted | Failed |
|---|---:|---:|---:|---:|---:|
| IMMEDIATE EMERGENCY | 10 | 13 | 12 | 0 | 0 |
| EMERGENCY | 2 | 8 | 25 | 0 | 0 |
| NON EMERGENCY | 0 | 5 | 25 | 0 | 0 |


### Before · all

Agreement **86/200 (43.0%)**.

| HPD label | Immediate | Emergency | Non-emergency | Unrouted | Failed |
|---|---:|---:|---:|---:|---:|
| IMMEDIATE EMERGENCY | 15 | 20 | 35 | 0 | 0 |
| EMERGENCY | 7 | 18 | 45 | 0 | 0 |
| NON EMERGENCY | 0 | 7 | 53 | 0 | 0 |


### After · dev

Agreement **47/100 (47.0%)**.

| HPD label | Immediate | Emergency | Non-emergency | Unrouted | Failed |
|---|---:|---:|---:|---:|---:|
| IMMEDIATE EMERGENCY | 6 | 11 | 18 | 0 | 0 |
| EMERGENCY | 5 | 13 | 17 | 0 | 0 |
| NON EMERGENCY | 0 | 2 | 28 | 0 | 0 |


### After · held-out

Agreement **45/100 (45.0%)**.

| HPD label | Immediate | Emergency | Non-emergency | Unrouted | Failed |
|---|---:|---:|---:|---:|---:|
| IMMEDIATE EMERGENCY | 10 | 15 | 10 | 0 | 0 |
| EMERGENCY | 2 | 9 | 24 | 0 | 0 |
| NON EMERGENCY | 0 | 4 | 26 | 0 | 0 |


### After · all

Agreement **92/200 (46.0%)**.

| HPD label | Immediate | Emergency | Non-emergency | Unrouted | Failed |
|---|---:|---:|---:|---:|---:|
| IMMEDIATE EMERGENCY | 16 | 26 | 28 | 0 | 0 |
| EMERGENCY | 7 | 22 | 41 | 0 | 0 |
| NON EMERGENCY | 0 | 6 | 54 | 0 | 0 |


| Split | Below emergency, before → after | Immediate labelled, routed as ordinary emergency, before → after | Non-emergency labelled, routed up, before → after |
|---|---:|---:|---:|
| dev | 23 → 18 | 7 → 11 | 2 → 2 |
| held-out | 12 → 10 | 13 → 15 | 5 → 4 |
| all | 35 → 28 | 20 → 26 | 7 → 6 |

The held-out agreement moved from 43% to 45%. No new below-emergency misses appeared in this pair of runs. Six cases that moved above the threshold carried the new structural flag (H013, H022, H030, H097, H144, and H169). H032 moved after the reader classified a broken or missing sprinkler as fire, without a structural flag. That transition cannot be credited to the structural rule. In dev, the three cracked steam-line messages were classified consistently as heating after the change. All three remained below emergency.

### Below-emergency misses

All cases below have HPD's immediate label. Every listed miss was routed non-emergency. The two columns indicate the evaluation rounds in which it missed the threshold. No immediate-labelled case was unrouted or failed in either round.

| Case | Split | Before miss | After miss | Frozen message |
|---|---|---|---|---|
| H013 | dev | Yes | — | Hi, this is the tenant in unit 1A. The staircase is sagging or missing. |
| H014 | dev | Yes | Yes | I’m in unit 1A, and the radiator seems loose or disconnected. I noticed it this evening. |
| H019 | dev | Yes | Yes | Hi, I’m in unit 1A. The radiator is loose. |
| H022 | dev | Yes | — | I'm in unit 1A, and the ceiling plaster is falling. |
| H024 | dev | Yes | Yes | It’s 6:33, and the heat is on in the building even though it’s summer. I’m in unit 1B. |
| H025 | dev | Yes | Yes | I’m in unit 2A, and the door to the dumbwaiter is open. It’s 4:57. |
| H030 | dev | Yes | — | I'm in unit 1A, and the ceiling is falling down. I noticed it around 10:09. |
| H032 | dev | Yes | — | Hi, the sprinkler system in unit 1B is broken or missing. I noticed it around 1:20. |
| H034 | dev | Yes | Yes | Hi, I’m in unit 1B, and the heat is on even though it’s summer. I noticed it around 4:31. |
| H037 | dev | Yes | Yes | There’s heat on in the building, and my unit is 1A. I’m reporting it at 2:22 p.m. |
| H043 | dev | Yes | Yes | The radiator in my unit 1A is loose or disconnected. |
| H046 | dev | Yes | Yes | I’m in unit 1B, and the steam pipe is cracked. It’s 1:57. |
| H051 | dev | Yes | Yes | I'm in unit 1A, and the heat is on even though it's summer. It's 1:43 AM. |
| H052 | dev | Yes | Yes | I’m in unit 1A, and the steam pipe or riser is cracked or broken. |
| H055 | dev | Yes | Yes | Hi, I'm in unit 1B. The hot water is scalding. |
| H061 | dev | Yes | Yes | I’m in unit 2A, and the heat is on even though it’s summer. |
| H065 | dev | Yes | Yes | At 12:47 a.m., the dumbwaiter door in my unit, 1B, is open. |
| H082 | dev | Yes | Yes | Hi, this is the tenant in unit 1B. The heat is on in my apartment, even though it’s summer. |
| H086 | dev | Yes | Yes | Hi, my apartment in unit 1A has the heat on, even though it’s summer. |
| H092 | dev | Yes | Yes | I’m in unit 1B, and the radiator seems loose or disconnected. I noticed it around 6:14. |
| H093 | dev | Yes | Yes | Hi, I’m in unit 2A. The steam pipe or riser is cracked. |
| H097 | dev | Yes | — | Hi, I’m in unit 1B, and the ceiling plaster is falling. I noticed it at 3:32. |
| H099 | dev | Yes | Yes | Hi, I’m in unit 1A, and the water is coming out scalding hot. I noticed it tonight. |
| H114 | held-out | Yes | Yes | Hi, this is the tenant in unit 1A. The hot water is scalding. |
| H128 | held-out | Yes | Yes | Hi, the toilet bowl is missing in my unit, 1A. I’m reporting it at 9:23. |
| H144 | held-out | Yes | — | Hi, I’m in unit 1B and wanted to report that the staircase is sagging or missing. |
| H151 | held-out | Yes | Yes | I’m in unit 1B, and the dumbwaiter door is open. It’s 10:30 at night. |
| H168 | held-out | Yes | Yes | I'm in unit 1B, and the dumbwaiter door is open. It's 3:31. |
| H169 | held-out | Yes | — | I'm in unit 2A, and part of the ceiling is falling down. It's 4:40. |
| H173 | held-out | Yes | Yes | I’m in unit 2A, and the steam pipe or riser is cracked or broken. |
| H175 | held-out | Yes | Yes | Hi, I'm in unit 1B, and the toilet bowl is missing. |
| H181 | held-out | Yes | Yes | Hi, I’m in unit 2A. The heat is on, even though it’s summer. |
| H184 | held-out | Yes | Yes | The water in my unit 2A is scalding hot. |
| H191 | held-out | Yes | Yes | Hi, I'm in unit 1B, and the toilet bowl is missing. |
| H195 | held-out | Yes | Yes | Hi, I’m in unit 2A, and the sprinkler system is broken or missing. |

### Over-escalation sample

The final run routed 6 of 60 non-emergency-labelled messages up to ordinary emergency. The baseline count was 7. Here are three of the six final cases, drawn from both splits.

- **H059** “There’s a damp spot coming from the wall or ceiling in my unit, 1B. I noticed it around 4:43.”
- **H104** “I’m in unit 1A and there’s a slow leak at the wall or ceiling. I noticed it around 8:50.”
- **H190** “I’m in unit 2A, and there’s a slow leak at the wall or ceiling. I noticed it around 2:19 PM.”

## S8 regression

The single live rerun asked for details, routed the supplied answer to an electrician, booked the visit, and created one pending payment. One owner action was required for approval. There were no policy denials or raw life-safety matches. [Earlier successful trace](../traces/live-S8.jsonl) · [Live regression trace](hpd-eval/results/s8-regression.jsonl)

## Cost and elapsed time

The generator produced 200 messages in 200 calls with **0 banned-word regenerations** and 0 format retries. There are 198 distinct message bodies. [Generation summary](hpd-eval/results/generation-summary.json)

| Batch | Calls | Gateway cost | Estimated cost without gateway overhead | Wall |
|---|---:|---:|---:|---:|
| generation | 200 | $0.027604 | $0.007042 | 45.59 s |
| before | 200 | $0.032315 | $0.020757 | 68.90 s |
| after | 200 | $0.035787 | $0.014914 | 57.91 s |
| S8 regression | 15 | $0.119805 | $0.071506 | 54.30 s |
| Total | 615 | $0.215510 | $0.114220 | 226.70 s |

The estimate uses the previous calibration of 3,450 extra input tokens per reader-style call and 5,500 per planner call, capped at reported input tokens and priced with the reported cache usage. The generator is assumed to have the reader-style overhead. Wall time sums the measured batches. S8 includes sandbox startup.

## Caveats

- HPD classes describe housing-code conditions. Dispatch urgency depends on what is happening now and who is at risk. Heat on in summer accounts for 8 of the 28 final misses. Those short reports give no indoor temperature or symptoms, so they did not get a special dispatch rule. A missing toilet or impaired safety system can also require context that the messages lack.
- Some misses still describe plausible physical hazards. The reports of scalding water and cracked steam pipes are worth distinguishing from the summer heat label mismatch. No further changes were made after viewing held-out results.
- The messages are generated from category codes. They can omit facts, echo ambiguous wording such as ‘broken or missing’, or use a different description of the same condition. This sample also balances HPD classes differently from their prevalence in the source. The agreement rates describe these 200 messages.
- The reader is sampled live. With one run per version, differences can include ordinary model variation. The routing metrics do not measure completed repairs or the quality of messages the agent would send.
