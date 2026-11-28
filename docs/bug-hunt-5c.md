# Phase 5c bug hunt

Reviewed the Phase 5b range `132e56f..41e8a73`. Locations below identify the affected code in the Phase 5c tree. C01–C06 are regressions or incomplete fixes in Phase 5b. The remaining findings came from the Phase 5c changes and validation.

| ID | Severity | Location | Failure and trigger | Confirmed before fix | Fixed |
|---|---|---|---|---|---|
| C01 | High | `src/nightsuper/reader.py:243`, `src/nightsuper/runner.py:344` | The budget rejects a retry after malformed reader output, losing a recognized immediate hazard from the first attempt. | Failing safety-notice test | Yes |
| C02 | High | `src/nightsuper/runner.py:527` | A tenant withdraws a booking while a booking confirmation is queued. The stale confirmation fails at release and prevents replanning. | Failing queued-confirmation test | Yes |
| C03 | Medium | `src/nightsuper/runner.py:519`, `src/nightsuper/runner.py:752` | A lower quote arrives after verification but before payment release. The bill stays verified and the release becomes a generic tool failure. | Failing payment-hold test | Yes |
| C04 | Medium | `src/nightsuper/workflow.py:53`, `src/nightsuper/policy.py:102` | New tenant hours after a completed reschedule make the earlier visit look withdrawn and prevent payment for a valid bill. | Failing rescheduled-invoice test | Yes |
| C05 | Medium | `src/nightsuper/policy.py:346`, `src/nightsuper/runner.py:1055` | A late tenant message fails at the hourly cap. A late code-generated notice can bypass the cap. | Two failing release tests | Yes |
| C06 | Medium | `src/nightsuper/llm.py:105` | A temporary provider error now fails the step immediately after hidden SDK retries were disabled. | Failing transient 503 test | Yes |
| C07 | Medium | `docker-compose.yml:2` | A different Compose project name and alternate ports still overwrite the existing app's image tag. The same tag makes cleanup ambiguous. | Compose image resolution | Yes |
| C08 | High | `src/nightsuper/workflow.py:13`, `src/nightsuper/confirmation.py:33` | Comparing visit evidence timestamps as strings can exclude a valid input when one timestamp uses a different offset. | Cold S1 replay, live S1 and policy tests | Yes, in the visit-history commit |
| C09 | Medium | `src/nightsuper/policy.py:242`, `src/nightsuper/runner.py:1242` | The owner approves an accepted bank release before Resume. Local settlement recognizes it, but the close rule still requires a pending payment. | Failing close policy test | Yes |
| C10 | Medium | `src/nightsuper/__main__.py:29`, `src/nightsuper/monitor.py:260` | An immediate Resume can be rejected while the stopped process still owns the service worker and run lock. | Failing monitor test, run-lock inspection | Yes |
| C11 | Medium | `src/nightsuper/outbox.py:63` | Two late sends can fit by their original queue times while actually going out in the same hour. | Failing two-send test | Yes |
| C12 | Medium | `tests/trap-pack/compose.yml:11`, `tests/trap-pack/compose.yml:19` | The trap override uses the shared agent tag and creates an unused network per sandbox. The shared tag tested an older build, and concurrent sandboxes exhausted this daemon's address pools. | Compose resolution and failed clone startup | Yes |
| C13 | Low | `tests/policy_fuzz.py:102` | The payment fuzz fixture uses a placeholder receipt date. After the visit-history check, that fixture cannot exercise a valid elapsed visit. | Fixture inspection and policy test failures from the same placeholder pattern | Yes |

## Review notes

- A direct vendor invoice on an order with no booking already went to owner review before Phase 5b. This review preserved that payment boundary. A visit that was withdrawn before it ended is still ineligible for automated payment.
- R1 permits the source tenant's own quotation and blocks quotations from the linked household. Both cases have policy assertions.
- The new invoice hold paths advance to owner review. The lower-quote test verifies the hold and escalation reason. Quiet hours still apply only to non-emergency tenant mail. The canonical life-safety and owner notifications replay in their recorded order.
- A model attempt that reports no usage still retains its spend reservation. One explicit retry is allowed if the second reservation fits. The SDKs still have automatic retries disabled.

## B16

The blocked adapters covered Stop and all receipt outcomes for SMTP, CalDAV and the bank. Adapter integration checks query the real sandbox services. An unavailable receipt leaves the item visible in the outbox and creates a local owner action with `release_unconfirmed`. A settled bank payment can already have been approved by the owner. [Phase 5b finding](bug-hunt-5b.md)

See the [live recheck](../tests/live-recheck-5c/README.md) and [validation report](phase5c-validation.md) for results.
