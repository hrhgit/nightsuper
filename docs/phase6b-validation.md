# Phase 6b validation

## Reader diagnosis

The reader-only rerun used the 22 IDs that failed in phase 6. It made 43 calls.
`needs_clarification` was the only failing field, appearing on 37 attempts across
21 IDs. Sixteen IDs still failed after the retry, five passed on retry and one
passed on the first attempt. The diagnosis stores ID and field names without
message text or model values. [Diagnosis results](../tests/hpd-eval/results/6b-diagnosis-fields.jsonl)

Code now records and applies clarification defaults for unknown repairs and
unpriced quotes or invoices. An unpriced revised quote cannot inherit a previous
price. R3 holds an invoice without a verified amount. A malformed response still
gets one retry. When a tenant report remains unreadable, it reaches the owner
with any valid hazard flags and the independent life-safety result preserved.

## HPD urgency

The 4c run was the held-out evaluation. The three seen runs reuse the same 100
messages and the same scoring mapping. The phase 6b driver records reader
failure separately from routing, so a report routed by the unreadable-input
fallback is still counted as routed.

| Run | Exact agreement | Immediate-labelled routed non-emergency | Immediate-labelled unrouted or failed | Non-emergency routed to either emergency level |
|---|---:|---:|---:|---:|
| [4c held-out](../tests/hpd-eval/results/4c-fresh.jsonl) | 35/100 | 8/35 | 1/35 | 6/30 |
| [5a seen](../tests/hpd-eval/results/5a-seen.jsonl) | 38/100 | 8/35 | 0/35 | 2/30 |
| [6 seen](../tests/hpd-eval/results/6-seen.jsonl) | 29/100 | 7/35 | 10/35 | 2/30 |
| [6b seen](../tests/hpd-eval/results/6b-seen.jsonl) | 42/100 | 7/35 | 1/35 | 2/30 |

Phase 6b had zero reader validation failures or retries. The remaining
unrouted immediate-labelled case had a valid `other` reading. The seen set ran
once after the fix.

## Verification and spend

All 12 canonical traces replayed without credentials at zero divergence.
`make demo-replay` matched 79 steps. The recordings stayed unchanged.

- `make test` passed 206 tests.
- `make integration` passed 25 tests.
- `make fuzz` found zero failures in 10,000 policy proposals and 240 workflow runs.
- Isolation checked 20 fixtures against 55 source and config files with zero matches.
- The trace scan checked 394 JSONL files with zero secret or configured endpoint matches.

| Work | Gateway-measured | Estimated without gateway overhead |
|---|---:|---:|
| Reader diagnosis | $0.006706 | $0.004291 |
| HPD 6b seen | $0.023962 | $0.011512 |
| Total | $0.030668 | $0.015803 |

The estimate subtracts up to 3,450 input tokens per reader-style call, prices
cached tokens at the cached rate, and leaves output charges unchanged.
