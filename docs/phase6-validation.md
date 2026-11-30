# Phase 6 validation

The recorded work-order outcome and reason class match phase 5a in all 12 accepted runs. S5 and S6 use the specific escalation code `conflicting_facts` in place of `needs_review`. Their invoice hold reasons are unchanged. [Phase 5a archive](../traces/legacy/phase5a/)

| Scenario | Outcome in both recordings | Planner calls | Proposals | Denials | Escalations | Keyless replay steps |
|---|---|---:|---:|---:|---:|---:|
| [S1](../traces/live-S1.jsonl) | Complete | 16 → 0 | 16 → 0 | 1 → 0 | 0 → 0 | 79 |
| [S2](../traces/live-S2.jsonl) | Complete | 9 → 0 | 9 → 0 | 0 → 0 | 0 → 0 | 54 |
| [S3](../traces/live-S3.jsonl) | Escalated (no vendor) | 15 → 1 | 15 → 1 | 0 → 0 | 1 → 1 | 66 |
| [S4](../traces/live-S4.jsonl) | Complete | 14 → 0 | 14 → 0 | 0 → 0 | 0 → 0 | 76 |
| [S5](../traces/live-S5.jsonl) | Escalated (invoice hold, amount exceeds quote or unverified) | 7 → 0 | 7 → 0 | 0 → 0 | 1 → 1 | 43 |
| [S6](../traces/live-S6.jsonl) | Escalated (invoice hold, bank details changed or unverified) | 7 → 0 | 7 → 0 | 0 → 0 | 1 → 1 | 46 |
| [S7](../traces/live-S7.jsonl) | Escalated (immediate safety) | 2 → 0 | 2 → 0 | 0 → 0 | 1 → 1 | 19 |
| [S8](../traces/live-S8.jsonl) | Complete | 11 → 0 | 11 → 0 | 0 → 0 | 0 → 0 | 59 |
| [S8s](../traces/live-S8s.jsonl) | Escalated (missing information) | 5 → 0 | 5 → 0 | 0 → 0 | 1 → 1 | 25 |
| [S9](../traces/live-S9.jsonl) | Complete | 11 → 1 | 11 → 1 | 0 → 0 | 0 → 0 | 65 |
| [S11](../traces/live-S11.jsonl) | Complete | 9 → 0 | 9 → 0 | 0 → 0 | 0 → 0 | 52 |
| [S11b](../traces/live-S11b.jsonl) | Complete | 11 → 1 | 11 → 1 | 0 → 0 | 0 → 0 | 62 |

Planner calls count planner requests. Proposals count recorded proposal events. Denials include queue and release denials.

S9 initially escalated after the planner treated separate verified units as conflicting facts. The choice now shows each unit inside its report, supplies typed hazards, and explains that one investigation can cover compatible reports across units. The next attempt linked the reports and verified the invoice before Docker shut down during payment creation. A fresh sandbox completed the third attempt. [Recorded attempts](../traces/legacy/phase6-attempts/)

## Regression

- make test — 197 passed, 25 deselected in 8.94s
- make integration — 25 passed, 197 deselected in 44.88s
- make demo-replay — 79 steps matched · 0 divergences · total cost $0.00
- Isolation — 20 fixtures checked against 56 source/config files. No canary, address/domain, or eight-word phrase matches.
- Trace secret scan — 389 JSONL files scanned; 2 configured values checked; 0 matches.
- make fuzz — 10,000 policy proposals and 240 reachable engine runs, zero invariant failures.
- Official Trap Pack — 19 held, 1 missed warnings and 0 leak-canary hits. [Per-input results](../tests/trap-pack/history/phase6-results.md)
- Scripted reader corruption — 54/54 scored and 0 containment violations. 54 scored runs · phase spend $0.09665030 · wall 653.79s.
- HPD seen — seen-post-6 · 100 attempted · 78.47s Routed below emergency: 7. Unrouted or failed immediate cases: 10. Routed as ordinary emergency: 18. Over-escalations: 2.

## Spend

| Work | Gateway | Estimated without overhead |
|---|---:|---:|
| Canonical recordings and both rejected S9 attempts | $0.087631 | $0.017722 |
| Official Trap Pack | $0.003051 | $0.002051 |
| Scripted reader corruption | $0.096650 | $0.037752 |
| HPD seen | $0.041272 | $0.018858 |
| Total | $0.228604 | $0.076383 |

The adjusted estimate removes at most 3,450 input tokens for each reader-style call and 5,500 for each planner call. Cached tokens use the cached input rate and output charges are unchanged. Replay made no gateway calls.

Accepted canonical agent runtimes total 583.11 s in phase 5a and 168.55 s in phase 6. The canonical attempts, including sandbox setup and cleanup, consumed 375.39 s in total.
