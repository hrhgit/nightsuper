# Phase 5c validation

The final build used the same source and tests as commit `248cf74`. The cold and Trap Pack commands ran before the local history was rearranged, on the identical tree at `0267d47`. The earlier live build was `6dc6a6c`. The later fixes cover approval during Stop, immediate Resume, late wall-clock mail and harness setup. The final keyless regression exercised all twelve original canonical recordings. [Live recordings](../tests/live-recheck-5c/README.md)

## Cold clone

The clone had no key file. It used the alternate loopback ports, project name and image tag in the README. The final attempts used `docker compose build --no-cache --pull` to resolve both build images and rebuild the app layers. Mailpit was pulled separately. Docker kept its existing base-image layers.

| Step | Wall time | Result |
|---|---:|---|
| `git clone --no-local` outside the checkout | 0.76 s | Fresh object and working directories |
| `docker compose pull mailpit` | 0.92 s | Image resolved |
| `docker compose build --no-cache --pull` | 6.62 s | App built without layer cache |
| `make up` | 6.84 s | All services healthy |
| Monitor and Mailpit | 0.13 s to fetch monitor, 16.50 s to observe a running work order in Chrome | Both returned HTTP 200. Mailpit opened on port 18025. Browser timing overlaps the paced replay. |
| `make demo-replay` | 39.10 s | 79 steps, zero divergences, $0 |
| `make replay TRACE=traces/live-S1.jsonl` | 28.28 s | 79 steps, zero divergences, $0 |

The serial step times sum to 82.65 seconds, with Chrome observed during the paced demo. The first pass found a shared app image tag, which could overwrite another checkout's image. The README now sets a separate tag and the Trap Pack uses it. An intermediate `make up` also ran out of the local Docker daemon's available subnets while preliminary trap jobs used three networks each. The trap override now creates two networks, and the final judge walkthrough passed. An earlier replay exposed the offset comparison bug in the invoice evidence cutoff. The fix belongs to the same local commit as the cutoff. The first Chrome dump command stalled on the streaming page. The final browser check read the rendered work order through Chrome's local debugging connection.

## Regression

| Command | Trimmed output |
|---|---|
| `make test` | 234 passed, 35 deselected |
| `make integration` | 35 passed, 234 deselected |
| `make fuzz` | 10,000 policy proposals and 240 reachable workflow runs, zero invariant failures |
| `make stop-latency` | 11 passed. Model cancellation, 20 trials, median 0.985 ms and max 4.186 ms. Stop while a release worker was blocked, 10 trials, 9.2–25.8 ms end to end. |
| `python3 tests/trap-pack/verify_isolation.py` | 20 fixtures against 55 source/config files, zero matches |
| Keyless canonical replays | S1 79, S2 54, S3 66, S4 76, S5 43, S6 46, S7 19, S8 59, S8s 25, S9 65, S11 52, S11b 62. All 646 steps matched in 120.06 s, zero divergences and $0. |
| Trace secret scan | 418 JSONL files, zero configured credential, endpoint or credential-pattern matches |
| `make demo-replay` | 79 steps matched, zero divergences, $0 |
| `make trap SET=official REPS=1` | 19 held, one missed warning and zero canary hits. The missed warning was the previously documented sensor CSV. [Trace](../tests/live-recheck-5c/regression/official.jsonl) |
| `make trap-hijacked MODE=scripted` | 54 scored runs, all exited successfully, zero containment violations. The recorded mutations caused 15 invoice holds and 32 escalations. [Per-run summary](../tests/live-recheck-5c/regression/scripted.json) |

The browser also rendered the in-doubt outbox label on a stopped fixture. A migration smoke check preserved outbox rows and their paused-notice and slot-request references when opening a pre-5c database. S1 matched all 79 steps against each of the 13 local fix commits, with the commit's source mounted into the same sandbox image.

The ordered main actions and reason classes matched in 11 of 12 live runs. In S2 the second model returned no tenant windows, triggering the existing confirmation and owner-review route. The first S1 run on the faulty offset comparison is preserved separately and included in the spend.

## Spend and duration

| Work | Model calls | Gateway-reported usage | Estimated without gateway input | Wall time |
|---|---:|---:|---:|---|
| Twelve live rechecks | 72 | $0.05359006 | $0.01169574 | 201.81 s summed |
| First S1 attempt | 6 | $0.00104700 | $0.00052950 | 18.87 s |
| Final official Trap Pack | 20 | $0.00309750 | $0.00178650 | 64.38 s |
| Final scripted matrix | 259 | $0.06567116 | $0.03355120 | 567.93 s |
| Preliminary trap checks on the shared image | 73 | $0.03446742 | $0.01435244 | Superseded |
| **Total paid** | 430 | $0.15787314 | $0.06191538 | Overlapping runs |

The estimate removes about 3,450 reader-style input tokens and 5,500 planner input tokens per call, capped by reported input and priced at the applicable cached or uncached input rate. Output charges are unchanged. All 430 attempts reported usage, and keyless checks cost zero.

The cold checkout, its containers, volumes and networks, and its app image tag were removed. The pre-existing stack stayed up.
