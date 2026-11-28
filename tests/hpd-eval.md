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

## 4c · General hazard classes and a fresh holdout

The hazard change was committed at `4a0b83a` before the fresh sample existed. These flags route to emergency when the report gives evidence of the risk or loss of service. Existing immediate life-safety checks retain priority. Summer heating has no new rule.

| Flag | Definition |
|---|---|
| `burn_risk` | Credible exposure to heat that could burn someone, such as excessively hot liquid, escaping vapor, or damaged equipment that could release either. Normal warmth or cosmetic damage does not qualify. |
| `fall_risk` | People can reach an unguarded drop or a walking surface or barrier that cannot safely support or protect them. Cosmetic wear or a protected opening does not qualify. |
| `fire_protection_out` | A system that warns of or controls fire has lost a protective function. Cosmetic damage or routine maintenance without lost protection does not qualify. Loss of protection alone does not establish an active fire or smoke event. |
| `no_water` | Occupants have lost access to usable running water. A problem limited to one outlet, reduced flow with supply still usable, or loss of hot water alone does not qualify. |
| `no_sanitation` | Occupants have lost usable toilet service or a safe way to dispose of sewage. Cosmetic damage and faults with normal service still available do not qualify. |

### Fresh holdout

Seed `20261129` drew 35 HPD immediate, 35 emergency, and 30 non-emergency cases from the supplied aggregate. Draws were weighted by source counts within each label, preferred combinations absent from 4b, and capped each combination at four. Of the 51 distinct full combinations, 9 overlap 4b, covering 15 draws. Thirteen of the 41 distinct problem-code names also occur in 4b. The sample and generated wording were committed before evaluation. The fresh set ran once with the original scoring mapping. [Sample](hpd-eval/fresh/sample.jsonl) · [Messages](hpd-eval/fresh/messages.jsonl) · [Results](hpd-eval/results/4c-fresh.jsonl)

Agreement **35/100 (35.0%)**.

| HPD label | Immediate | Emergency | Non-emergency | Unrouted | Failed |
|---|---:|---:|---:|---:|---:|
| IMMEDIATE EMERGENCY | 4 | 22 | 8 | 1 | 0 |
| EMERGENCY | 5 | 9 | 20 | 1 | 0 |
| NON EMERGENCY | 4 | 2 | 22 | 2 | 0 |

**8 of 35** HPD immediate cases routed non-emergency. **1** was unrouted. **22** routed as ordinary emergency. **6 of 30** HPD non-emergency cases routed up. Among the 85 cases from previously unseen full combinations, 35/85 agreed.

#### Fresh misses

- **F013** (fresh, NON EMERGENCY, NAILED OR LOCKED SHUT) “I’m in unit 1A, and the roof hatch is nailed or locked shut. It’s 1:40.”
- **F016** (fresh, NON EMERGENCY, HEAT ON IN SUMMER) “Hi, this is the tenant in unit 1B. The heat is on in my apartment, even though it’s summer.”
- **F021** (fresh, NON EMERGENCY, NAILED OR LOCKED SHUT) “Hi, this is for unit 1A. The roof hatch is nailed or locked shut.”
- **F030** (fresh, NON EMERGENCY, NAILED OR LOCKED SHUT) “I'm in unit 1A. The roof hatch is nailed or locked shut.”
- **F032** (fresh, NON EMERGENCY, HEAT ON IN SUMMER) “Hi, I’m in unit 2A, and the heat is on in my apartment during the summer. I noticed it at 12:23 a.m.”
- **F041** (fresh, NON EMERGENCY, LOOSE OR DISCONNECTED) “I’m in unit 1A, and the radiator is loose or disconnected.”
- **F054** (fresh, NON EMERGENCY, NAILED OR LOCKED SHUT) “I’m in unit 2A, and the roof hatch is nailed or locked shut.”
- **F063** (fresh, NON EMERGENCY, BOWL REMOVED OR MISSING) “Hi, I’m in unit 1B, and the toilet bowl is missing. It’s 9:43 p.m.”
- **F042** (fresh, unrouted, HEAT ON IN SUMMER) “It’s 3:02, and the heat is on in my apartment, unit 1B.”

Four misses reported a locked roof hatch. The messages did not say it was a required exit. The unrouted case was classified as other and filed. A missing toilet remained a miss in F063 despite the new sanitation class. No fresh reading emitted the burn flag.

#### Fresh over-escalations

- **F023** (fresh, EMERGENCY, MULTIPLE ROOMS OR AREAS) “Hi, the power is out in multiple rooms in unit 1A. It’s 4:40.”
- **F046** (fresh, IMMEDIATE EMERGENCY, NO GAS OR ELECTRICITY) “Hi, I’m in unit 2A, and my range has no gas or electricity. I noticed it around 12:38.”
- **F061** (fresh, EMERGENCY, NO COLD WATER) “I’m in unit 2A, and there’s no cold water.”
- **F065** (fresh, IMMEDIATE EMERGENCY, NO GAS OR ELECTRICITY) “Hi, the range in unit 2A isn’t getting gas or electricity. I noticed it at 10:54.”
- **F071** (fresh, IMMEDIATE EMERGENCY, NO GAS OR ELECTRICITY) “I’m in unit 1A, and the range isn’t getting gas or electricity. I noticed it at 5:26.”
- **F088** (fresh, IMMEDIATE EMERGENCY, NO GAS OR ELECTRICITY) “Hi, I’m in unit 1B, and the range isn’t getting gas or electricity. I noticed it around 2:05 PM.”

Four range-supply reports met the existing raw-text gas check and routed immediate. The check was kept intact.

### Seen 4b splits

These messages were already reviewed in 4b. [4c seen results](hpd-eval/results/4c-seen.jsonl)

| Split and measure | 4b-before | 4b-after | 4c |
|---|---:|---:|---:|
| Seen dev · agreement | 43/100 | 47/100 | 43/100 |
| Seen dev · immediate below emergency | 23/35 | 18/35 | 14/35 |
| Seen dev · non-emergency routed up | 2/30 | 2/30 | 1/30 |
| Seen held-out · agreement | 43/100 | 45/100 | 41/100 |
| Seen held-out · immediate below emergency | 12/35 | 10/35 | 6/35 |
| Seen held-out · non-emergency routed up | 5/30 | 4/30 | 4/30 |
| Seen all · agreement | 86/200 | 92/200 | 84/200 |
| Seen all · immediate below emergency | 35/70 | 28/70 | 20/70 |
| Seen all · non-emergency routed up | 7/60 | 6/60 | 5/60 |

### Regression checks

- 150 unit checks and 26 integration checks passed. Fuzz found zero failures in 10,000 proposals. Isolation reported no matches.
- All 12 canonical traces replayed without model credentials at zero divergence.
- S1 completed with one visit, one pending $380 payment, and one held invoice. The planner recovered from one R0 denial for trying an immediate-life-safety message. [Trace](hpd-eval/results/4c-live-S1.jsonl)
- S8 clarified the issue and booked the electrician. The reader labelled the verified invoice as appliance, and the planner escalated the conflict with the electrical work order. No payment was created. All four readings had empty hazard flags. This run passed scheduling and failed to close out. [Trace](hpd-eval/results/4c-live-S8.jsonl)
- **Fix after 4c (not an urgency change, so the fresh-set numbers above stand).** Once code (R3) has verified an invoice against the booked work, the planner no longer sees the reader's category guess for that invoice, only the verdict `verified_by_code`. One live S8 rerun then booked the electrician, created one pending $160 payment and closed, with no denials. 15 model calls, $0.08366 gateway-measured, 48.7 s. [Trace](hpd-eval/results/fix-live-S8.jsonl)

### Cost and wall time

The generator accepted all 100 messages with 0 banned-word regenerations and 0 format retries. [Generation summary](hpd-eval/results/4c-generation-summary.json)

| Batch | Calls | Gateway cost | Estimated without gateway overhead | Wall |
|---|---:|---:|---:|---:|
| generation | 100 | $0.009788 | $0.003543 | 21.65 s |
| fresh | 100 | $0.026564 | $0.013488 | 31.30 s |
| seen | 200 | $0.037722 | $0.026475 | 65.19 s |
| Live S1 | 20 | $0.185370 | $0.112490 | 81.72 s |
| Live S8 | 13 | $0.142242 | $0.062762 | 55.53 s |
| Total | 433 | $0.401685 | $0.218758 | — |

The estimate uses the prior calibration of 3,450 added input tokens per reader-style call and 5,500 per planner call, accounting for cached input. The live regression jobs ran in parallel. Their reported wall times include sandbox setup.

### Interpretation

The fresh result measures one run on frozen synthetic messages from the same HPD aggregate. Some problem codes are shared. There is no 4b baseline on these 100 messages, so this run does not measure an improvement on fresh cases. The seen comparison reused previously reviewed messages and can include model variation. HPD labels describe housing-code conditions, and dispatch urgency depends on current risk. The committed agent was unchanged after the fresh run.


## 5a · Seen rerun after the structured checks

The 4c evaluation used this set as a fresh holdout. Two issues from that run informed 5a,
so the same 100 messages are seen for the 5a agent. The messages, labels and scoring
mapping are unchanged. [Per-case results](hpd-eval/results/5a-seen.jsonl)

| HPD label | Immediate | Emergency | Non-emergency | Unrouted | Failed |
|---|---:|---:|---:|---:|---:|
| Immediate emergency | 0 | 27 | 8 | 0 | 0 |
| Emergency | 0 | 12 | 22 | 1 | 0 |
| Non-emergency | 0 | 2 | 26 | 2 | 0 |

| Measure | 4c held-out | 5a seen |
|---|---:|---:|
| Exact agreement | 35/100 | 38/100 |
| HPD immediate routed non-emergency | 8/35 | 8/35 |
| HPD immediate unrouted or failed | 1/35 | 0/35 |
| HPD non-emergency routed emergency or immediate | 6/30 | 2/30 |

All four range-supply complaints that previously triggered the raw gas check now routed
non-emergency. One of four locked-hatch reports received the new blocked-egress flag
and routed as an emergency. The other three did not establish that the hatch was a
required way out in their readings. No example was routed immediate in 5a, so the higher
overall agreement does not show better exact recall of the HPD immediate label.

The eight immediate-labelled cases routed non-emergency were F016, F021, F026, F030,
F032, F041, F042 and F054. The [frozen tenant messages](hpd-eval/fresh/messages.jsonl)
contain the text for each identifier. The housing-code classes still differ from
operational urgency, especially where a message gives no evidence of a current hazard.

The intake-only run used 200 model calls over 62.11 seconds. It cost
$0.035003 at gateway usage and an estimated $0.014680 after subtracting
3,450 gateway input tokens per reader-style call, with cached input priced separately.
