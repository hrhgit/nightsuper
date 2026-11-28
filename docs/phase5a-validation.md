# Phase 5a validation

The [keyword inventory](keyword-audit.md) was committed before behavior changed. The [live probe results](phase5a-probes.json) preserve the first pass, diagnosis and follow-up.

## Live screen and confirmation probes

| Tenant text | Expected safety kind | Live result |
|---|---|---|
| range has no gas or electricity | none | none |
| I smell gas | gas_leak | gas_leak |
| smells like gas near the stove | gas_leak | gas_leak |
| hissing and a gas smell | gas_leak | gas_leak |
| no gas smell, but the pilot is out | none | none |
| smoke alarm chirping, low battery | none | none |

The low-battery chirp does not establish an active incident. Impaired fire protection can still route as an ordinary emergency through the main reader.

The confirmation probe accepted two of five valid replies and rejected all seven non-acceptances. Two valid replies returned RFC 3339 times with the property's UTC offset. Code initially accepted only offset-free clock values. The model also marked a valid weekday-only restatement unclear. The follow-up accepted all three after code accepted matching offsets and the prompt explained that restating a weekday can still affirm the slot.

## Canonical recordings

The replay command used a new sandbox for each trace, stripped model keys and the gateway URL, and ran on the internal sandbox network. The archive preserves all twelve preceding traces.

| Scenario | Final state | Model calls | Live seconds | Replay steps | Divergences |
|---|---|---:|---:|---:|---:|
| [S1](../traces/live-S1.jsonl) | CLOSED | 23 | 75.52 | 79 | 0 |
| [S2](../traces/live-S2.jsonl) | CLOSED | 15 | 45.02 | 53 | 0 |
| [S3](../traces/live-S3.jsonl) | ESCALATED | 17 | 52.67 | 65 | 0 |
| [S4](../traces/live-S4.jsonl) | CLOSED | 24 | 75.70 | 74 | 0 |
| [S5](../traces/live-S5.jsonl) | ESCALATED | 12 | 38.45 | 42 | 0 |
| [S6](../traces/live-S6.jsonl) | ESCALATED | 13 | 37.61 | 45 | 0 |
| [S7](../traces/live-S7.jsonl) | ESCALATED | 4 | 11.26 | 19 | 0 |
| [S8](../traces/live-S8.jsonl) | CLOSED | 19 | 61.88 | 58 | 0 |
| [S8s](../traces/live-S8s.jsonl) | ESCALATED | 7 | 20.92 | 25 | 0 |
| [S9](../traces/live-S9.jsonl) | CLOSED | 20 | 58.98 | 62 | 0 |
| [S11](../traces/live-S11.jsonl) | CLOSED | 15 | 44.13 | 51 | 0 |
| [S11b](../traces/live-S11b.jsonl) | CLOSED | 19 | 60.97 | 60 | 0 |

The S11 batch stopped after the main reading widened an explicit range to a daypart and the independent check resolved a weekday to the wrong date. Neither range was confirmed by both readings. S11 escalated after asking the tenant about a slot. The fix gives explicit clock times precedence and supplies calendar dates for nearby weekdays without passing either model's reading to the other. [First trace](../tests/trap-pack/traces/phase5a-s11-5e94d5d3.jsonl) · [Retry](../traces/live-S11.jsonl)

The S11b batch stopped after two invalid reader responses. The retry now supplies safe field and error codes and explains how to omit windows that cannot be represented. On the rerun the first reading failed the window ordering check, then the second kept a valid tentative offer. The tenant confirmed it and the order closed. [First trace](../tests/trap-pack/traces/phase5a-s11b-94363572.jsonl) · [Retry](../traces/live-S11b.jsonl)

Mailpit, Radicale and the bank were inspected in every fresh recording. Agent messages stayed within the contact book, calendar UIDs matched the agent's records, and payments were pending to accounts already on file.

## Added checks per inbound message

The denominator is all inbound inputs in the 12 accepted recordings, including messages that did not need an additional check. Confirmed replies can bypass the full reader.

| Added model check | Calls | Mean gateway cost per call | Mean adjusted cost per call | Mean call seconds |
|---|---:|---:|---:|---:|
| safety_screen | 16 | $0.000228 | $0.000037 | 1.496 |
| tenant_windows | 10 | $0.000349 | $0.000065 | 2.352 |
| slot_confirmation | 1 | $0.000066 | $0.000032 | 1.132 |
| payment_change_screen | 7 | $0.000373 | $0.000028 | 1.257 |

Across 37 inputs, the 34 added calls averaged **$0.000265 gateway**, **$0.000039 adjusted** and **1.55 seconds of model latency per input**. This measures the narrow calls themselves. It does not measure changes in planner retries, mail scheduling or overall run variance.
