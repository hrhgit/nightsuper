# Phase 5b bug hunt

Reviewed against 132e56f. Line numbers refer to that revision.

| ID | Severity | Location | Failure and trigger | Confirmed before fixes |
|---|---|---|---|---|
| B01 | Critical | src/nightsuper/runner.py:520,1036, src/nightsuper/policy.py:260 | Linking another household's report adds its description to the source order. An optional tenant update can quote it to the source household because R1 checks only order membership. | Code inspection |
| B02 | Critical | src/nightsuper/runner.py:267–297,316–325,878–897 | If a tenant's independent check is positive and the next model call exceeds the budget, the report loses the safety result. A reader-confirmed hazard can likewise be lost when corroborating hours. | Code inspection |
| B03 | Critical | src/nightsuper/runner.py:630–658, src/nightsuper/policy.py:282–289 | A bill can create a pending payment before the booked visit or after the tenant has withdrawn it. Intake treats the SCHEDULED state as sufficient evidence. | Code inspection. All canonical verified bills follow visit end. |
| B04 | Critical | src/nightsuper/runner.py:432–441 | After booking, a lower revised quote is recorded but leaves the prior price as the R3 basis. An invoice can pass against the superseded price. | Code inspection |
| B05 | High | src/nightsuper/runner.py:442–455 | When a tenant withdraws availability without replacement times during a hold, a queued booking or confirmation request remains. Release fails policy and escalates as a tool failure instead of replanning. | Code inspection |
| B06 | High | src/nightsuper/__main__.py:92–108, src/nightsuper/monitor.py:246–259 | An exception or budget stop can leave an open run marked running. The monitor denies a new session and accepts mail into the dead session. | Code inspection |
| B07 | High | src/nightsuper/monitor.py:72–83,242–275 | A later replay marker hides an open live session. Stop, Skip, Resume and Send as then point at the replay instead of the primary session. | Code inspection |
| B08 | High | src/nightsuper/llm.py:114–120,187,246 | Both SDKs can retry under one metered request. A transient failure or timeout can submit more requests without separate reservations or attempt records. | Code inspection |
| B09 | Medium | src/nightsuper/engine.py:80–88, src/nightsuper/runner.py:714–726 | The mail-capacity timer uses the end of the blocking window without subtracting outbox hold. If a deferred time is still inside capacity or quiet-hours limits, dispatch can wait longer than necessary. | Code inspection |
| B10 | Medium | src/nightsuper/runner.py:345–356 | A tenant availability reply referencing a closed order can fall back to the only active order for that unit, changing an unrelated repair's hours. | Code inspection |
| B11 | Medium | src/nightsuper/confirmation.py:114–126 | A reply to a newer message can be interpreted as accepting a pending slot based solely on an older ancestor in References. | Code inspection |
| B12 | Medium | src/nightsuper/runner.py:304–309 | If the reader fails on vendor mail matched to an escalated order, intake stores the input without an owner update. An unchanged redelivery is deduplicated. | Code inspection |
| B13 | Medium | src/nightsuper/reader.py:32–37,240–256 | A malformed first reply with an immediate hazard and a valid retry that omits it can produce a non-emergency reading. An invalid entry in the first response discards the whole hazard list. | Code inspection |
| B14 | High | Makefile:3–7,76–79, README.md:47–58 | Fixed port mappings prevent concurrent stacks. The keyless demo starts the main stack without suppressing the local env file. The first quickstart leads directly to a key-required command. | Port collision confirmed. Env-file selection and documentation inspected. |

## First clone

A local clone outside the checkout took about 1 second. I copied the example env file with empty credentials. The first make up failed after 1.51 seconds because an existing stack already owned loopback port 5232. A temporary Compose override gave the clone its own loopback ports. The successful walkthrough took 43.88 seconds: 6.48 seconds for make up, HTTP 200 from both the monitor and state endpoints, 26.25 seconds for make demo-replay, and 11.06 seconds for make replay TRACE=traces/live-S1.jsonl. Both replays matched 79 steps with zero divergences and zero model cost. Docker layers and service images were already cached. The clone's containers and volumes were removed separately from the running checkout.

## Safety review

The mock bank exposes a separate approval credential. The normal action schema has no approval action. R3 checks the vendor, account hash, amount, cap and existing payment. R1 checks contacts and R6 checks proposed booking windows. The documented sandbox trust in From remains in use. Intake separates attached messages from the outer sender, checks explicit order references against the sender's contact or unit, and strips common hidden HTML. The monitor serves untrusted fields as text and host mappings bind to loopback. These code observations and the existing 62 passing targeted tests cover the tested cases.

## Urgency evidence

F006 and F026 routed as non-emergency in 5a and 6 with empty hazard lists. In 6b they had fall_risk and fire_protection_out, respectively, and both routed as ordinary emergencies. Both flags map directly to ordinary emergency. The independent check looks for active life-safety incidents. The older outputs show missing reader flags. The records cannot isolate prompt wording, schema order or model variation as the cause. The current prompt already defines both flags, so the same set can be rerun once without tuning.

## Additional observations during regression

- **B15 · High · src/nightsuper/runner.py:910–923 and src/nightsuper/policy.py:291–293 at the baseline.** If a non-emergency tenant message's hold expires just before quiet hours and the real-time runner next polls just after quiet hours start, policy computes a later release but the caller still sends immediately. The code-generated duplicate notice takes the same path without a second quiet-hours check. Found while reviewing release behavior during regression. Code confirmation preceded the follow-up test and fix.
- **B16 · Medium · src/nightsuper/runner.py:103,898–907 and src/nightsuper/control.py:34–43 at the baseline.** SMTP, calendar, and bank release calls are synchronous. If a call is already blocked in I/O, the Stop handler waits for the event loop to regain control. Existing Stop tests cover held actions and cancellable model calls. The in-progress synchronous call limit was inferred and remains open. Interrupting these calls safely requires a design for whether the service accepted the effect and what Resume should do next.

## Disposition

B01 through B15 were confirmed by failing tests or the observed fresh-clone port collision and were fixed. B02 additionally has a Stop/Resume regression. B03's existing independent payment-screen tests now seed a completed visit so they still reach the original checks and assertions. B14 additionally has a browser and HTTP check for the mailbox link. B15 was confirmed in both the normal-message and code-generated-notice paths. B16 remains open for the reason above. [Paid and keyless results](phase5b-validation.md)

**Phase 5c disposition for B16:** Fixed. Stop marks an in-flight release in doubt without waiting for the service. Resume checks for a receipt before advancing the workflow.
