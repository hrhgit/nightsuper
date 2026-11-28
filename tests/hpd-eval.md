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
- The generator got only the three problem fields, a unit, and a time of day. Its output was frozen before scoring. The evaluator saw the frozen message, the unit and time, and ordinary intake facts. HPD labels and scoring files were outside both paid processes.
- Each case uses a fresh SQLite database and the production intake, reader, urgency, and order-opening code. The fixture date is 2026-11-28 in the property's time zone. The reader emits categories and hazard flags, so “reader urgency” means applying the urgency table to those fields without the raw-text or seasonal checks. The results separately record the raw life-safety check, reader immediate flags, rules result, routed urgency, and category. The planner never runs. Intake notice intents are captured without mail, calendar, or bank adapters.
- To repeat against the frozen messages, run `make hpd-eval RUN=my-run`, then `python3 tests/hpd-eval/score.py score data/hpd-eval/my-run.jsonl`. Use `SPLIT=dev` or `SPLIT=held-out` for a single split.

## Decision frozen from dev

The dev baseline routed 23 of 35 HPD immediate cases below emergency. Case H030 described a ceiling actively falling. The general fix adds an emergency hazard flag for credible, active structural failure. The instruction excludes cosmetic deterioration. It uses existing emergency handling and leaves the separate immediate life-safety rules intact.

Steam line damage was classified inconsistently across H046, H052, and H093. HPD's plumbing column is not the correct trade for every property. The general fix asks the reader to classify the affected building system and the skill needed for repair. It removes the named S8 device from the prompt. S8 will be rerun once as a regression check.

Summer heating, a loose radiator without a reported active hazard, and HPD labels for the status of safety equipment will not be turned into automatic dispatch rules just to match the labels. No held-out output was inspected when choosing these changes.
