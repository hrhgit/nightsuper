# Phase 5c live recheck

The 12 canonical scenarios ran with the configured model gateway on `6dc6a6c`. Comparison covers completion, escalation reason codes and the ordered main actions. It compares mail templates and recipients, visit times and replacements, payment vendor and amount, invoice holds, and whether orders were linked. Each scenario was run once on that build.

| Scenario | Outcome | Model calls | Gateway cost | Estimated without gateway input | Match |
|---|---|---:|---:|---:|---|
| [S1](live-S1.jsonl) | complete | 7 | $0.00111196 | $0.00055996 | Yes |
| [S2](live-S2.jsonl) | escalated · `missing_information` | 5 | $0.01374132 | $0.00229282 | No |
| [S3](live-S3.jsonl) | escalated · `no_vendor` | 3 | $0.01312628 | $0.00174678 | Yes |
| [S4](live-S4.jsonl) | complete | 10 | $0.00179292 | $0.00079398 | Yes |
| [S5](live-S5.jsonl) | escalated · `conflicting_facts` | 5 | $0.00064984 | $0.00045538 | Yes |
| [S6](live-S6.jsonl) | escalated · `conflicting_facts` | 6 | $0.00137610 | $0.00054810 | Yes |
| [S7](live-S7.jsonl) | escalated · `needs_review` | 2 | $0.00018854 | $0.00011954 | Yes |
| [S8](live-S8.jsonl) | complete | 8 | $0.00150472 | $0.00058576 | Yes |
| [S8s](live-S8s.jsonl) | escalated · `missing_information` | 2 | $0.00017284 | $0.00010384 | Yes |
| [S9](live-S9.jsonl) | complete | 10 | $0.01523866 | $0.00267518 | Yes |
| [S11](live-S11.jsonl) | complete | 6 | $0.00160324 | $0.00046474 | Yes |
| [S11b](live-S11b.jsonl) | complete | 8 | $0.00308364 | $0.00134966 | Yes |

The 12 runs made 72 calls, cost **$0.05359006** at gateway-reported usage and an estimated **$0.01169574** without gateway input, and took 201.81 seconds of summed run-command wall time. The estimate removes up to 3,450 input tokens per reader-style call and 5,500 per planner call, with the cached-input rate where applicable.

**S2.** The reader returned the same 05:00–08:00 window as the committed trace. The separate availability check returned an empty list. The workflow sent an exact-slot confirmation request, then escalated with `missing_information` after no reply. That is the existing safe path for uncorroborated hours. The recorded S2 still replays exactly.

**Earlier S1 attempt.** The first run reproduced the same time-zone bug as the cold replay. A valid bill was held as `visit_withdrawn` because the visit and input timestamps used different offsets. The trace is preserved separately. After the fix, S1 completed and matched. The earlier attempt used 6 calls, $0.00104700 gateway-measured, an estimated $0.00052950 without gateway input, and 18.87 seconds. [Earlier S1 trace](pre-fix/live-S1.jsonl)

The original canonical traces were preserved. The final keyless run checks all twelve against the current code.
