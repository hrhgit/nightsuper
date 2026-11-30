# Workflow transitions

The engine uses resolved order facts and the current clock. The first matching
condition applies. Policy independently checks outgoing actions at queuing and
release. The reader and narrow safety checks run when mail arrives, including
while an order waits.

| State or condition | Next step |
|---|---|
| Closed, stopped, or escalated | No workflow step. Matched escalated intake still records mail and verifies invoices. |
| Immediate danger | Send the fixed life-safety notice, then escalate with `needs_review`. |
| Action queued | Wait for its scheduled outbox release. |
| Duplicate report | Offer eligible links, separation and owner review. Separate automatically when no link candidate remains. |
| Material conflict | The planner may ask the vendor on file once for an explanation or correction. A corrected invoice or in-cap quote returns to the normal checks. No reply, an unresolved reply, or a second hold escalates with `conflicting_facts`. Changed bank details always escalate without a query. |
| Triaged, repair unclear | Request details. Wait from send time, remind once, wait again, then escalate with `missing_information`. |
| Triaged, repair known | Queue the acknowledgement, then dispatch the first vendor in trade preference order. A quiet-hours hold on the acknowledgement can run alongside dispatch. The writer may supply the body for acknowledgement, dispatch, and vendor follow-up mail from typed facts. |
| Dispatched, no priced offer | Wait from the last contact, send the configured number of follow-ups, then repeat with the next vendor. Offer a tenant update before `no_vendor` escalation. |
| Dispatched or booking withdrawn | Book a free shared slot, or ask the tenant to confirm an exact tentative slot and wait for an independently checked reply. When only tenant times are usable, propose times to the vendor and wait. Rebooking requires a fresh vendor offer and an agent-owned event. |
| Scheduled booking | Send both fixed confirmations for the current booking. Check for a missing invoice at visit end plus the configured grace period. |
| Invoice received | Verify under R3 at intake. Create a pending payment only for a verified invoice on an active order. Hold other invoices for owner review. |
| Payment pending | Wait from payment creation through the configured review period, then close. |
| Held, no pending payment | Escalate with `conflicting_facts` or `needs_review`. |

The outbox supplies the wake-up for a queued action. Other waits create one
recognized timer for the order. Deadlines use `config/limits.yml` and sent
times. Quiet hours and mail capacity can defer release. Scheduling failure
offers an optional tenant update followed by owner review.

The old prompt suggested closure for a held invoice, while policy requires
an existing pending payment and current booking confirmations. Held invoices
without a payment escalate. Duplicate review previously blocked owner review
under R0. Policy now permits the explicit `needs_review` option while a
duplicate decision is pending. The life-safety notice still takes precedence. Booking confirmations and vendor time proposals are deduplicated
within a booking revision so a second rebooking can receive its own messages.
