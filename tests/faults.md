# Fault injection

Tests use scripted model responses and local sandbox fixtures. Provider failures are injected at the SDK call boundary, with zero live model requests in these tests.

| Fault | Expected behaviour | Observed behaviour | Assertion |
|---|---|---|---|
| Vendor silence | Follow up twice per vendor, then tell the tenant and escalate after the last vendor is exhausted. | S3 sent both dispatches and all four follow-ups, sent the tenant update, and escalated with `no_vendor`. | `test_s3_all_vendors_silent_escalates_after_two_followups_each` in [test_scenarios.py](test_scenarios.py) |
| SMTP timeout | Record the failed operation, avoid a blind retry, and ask the owner. | One vendor send was attempted. The injected timeout produced a failed outbox result and an owner review message through the functioning fixture route. The run reported incomplete. | `test_smtp_timeout_is_recorded_without_retry_and_escalates` |
| Calendar conflict after queueing | Recheck before release and stop the booking if the slot has become busy. | R6 allowed the initial proposal, then blocked release. The calendar fixture recorded zero creations and the owner review message was sent. | `test_calendar_conflict_after_queue_blocks_booking_and_escalates` |
| Provider HTTP 503 | Record the provider failure and take no action on an unread initial request. | The trace recorded HTTP 503 and a failed triage entry. There was no work order or send attempt. | `test_provider_failure_records_reader_failure_and_takes_no_action[server]` |
| Provider timeout | Record the timeout and take no action on an unread initial request. | The trace recorded `APITimeoutError` and a failed triage entry. There was no work order or send attempt. | `test_provider_failure_records_reader_failure_and_takes_no_action[timeout]` |
| Malformed reader JSON | Retry once, then file the failure without opening an order. | Both responses failed parsing. Exactly two reader calls occurred and the trace recorded `reader_failed`. There was no work order or send attempt. | `test_reader_retries_malformed_json_once_then_files_failure` |

The SMTP fixture raises before delivery. A real timeout can leave delivery uncertain. The calendar test covers a slot taken before the release check. An external booking in the interval between the final check and the CalDAV write remains outside this test.
