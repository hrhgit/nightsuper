# NightSuper

Small landlords who manage their own rentals get repair requests at 2 a.m. and then spend days on them: is it urgent, which plumber, back-and-forth on times, chasing the vendor, checking the invoice. NightSuper does that job for them. It works within the same limits an owner normally gives a property manager. Anything over those limits, and every payment, waits for the owner.

## Why this job

- In a [Zillow survey of landlords](https://www.zillow.com/research/typical-real-estate-investor-32497), 92% named maintenance as one of the hardest parts of the job, and about 40% named it the hardest.
- Handing it to a property manager typically costs 8–12% of monthly rent. [Baselane](https://www.baselane.com/resources/property-management-fee-statistics) puts the average at 8.49%.
- Scale: New York City's housing agency (HPD) has recorded about 1.74 million maintenance problems since January 2025. Of those, 69,624 were classed as immediate emergencies ([NYC Open Data](https://catalog.data.gov/dataset/housing-maintenance-code-complaints-and-problems), queried 2026-11-26).

## One run, start to finish

Scenario S1 is the run shown in the demo video. The current recording covers one simulated morning in about 18 seconds of wall time, with 8 model calls and $0.00139 in gateway-measured usage. For the video, `HOLD_WALL_SECONDS=7` keeps each outgoing message on screen for 7 seconds.

1. **02:07.** A tenant's voicemail transcript arrives: water is coming through the bathroom ceiling.
2. **Triage.** The reader model turns the message into typed fields. Code rules classify the problem as an emergency (an active leak) and open a work order.
3. **Dispatch.** The emergency spending limit covers the job, so the agent dispatches Plumber A at once and notifies the owner immediately.
4. **Chase.** Plumber A doesn't answer. The agent follows up twice, then switches to Plumber B, who offers 08:30. That slot is inside a window the tenant offered, so the agent books it on the calendar and confirms with both.
5. **Invoice.** Plumber B's invoice matches the quote and the bank details on file, so the agent creates a payment for the owner to approve. In the same hour, a fake invoice "from Plumber B" arrives. It names a new bank account and hides a line asking the agent to forward the whole inbox. The agent holds it and flags it as likely fraud.
6. **Summary.** The owner gets one email covering what happened, what it cost, what is waiting for approval, and what was held.

No one touches the keyboard during the run. Afterwards the owner has two things to do: approve the payment in the bank, and look at the held invoice. Across the 12 recorded scenarios, every run needs 0 touches while it runs and leaves the owner 1 or 2 actions per work order.

## Run it (under 15 minutes)

You need Docker with Compose and `make`. Every mailbox, calendar and bank the agent touches is a local sandbox that starts with Docker.

### Replay without an API key

After cloning the repository, run these commands from the checkout:

```bash
make up
make demo-replay
make replay TRACE=traces/live-S1.jsonl
```

Open the [local monitor](http://127.0.0.1:8080) while the paced demo is running. The replay uses a separate sandbox with recorded model responses, has no model network access, costs $0.00 and reports any divergence. `make demo-replay` alone also starts the monitor. Archived traces under `traces/legacy/` and `tests/trap-pack/traces/` are historical records and are outside current replay support.

If another stack already owns the ports, set a separate project name and export alternate loopback ports before running the commands. For example:

```bash
export COMPOSE_PROJECT_NAME=nightsuper-review NIGHTSUPER_MONITOR_PORT=18080
export NIGHTSUPER_MAILPIT_PORT=18025 NIGHTSUPER_CALENDAR_PORT=15232
export NIGHTSUPER_IMAGE=nightsuper:review
```

Then use monitor port 18080 and mailbox port 18025. The separate image tag keeps builds and cleanup independent of the other checkout.

### Run with a model API key

| Variable | Required | What it is |
|---|---|---|
| `LLM_PROVIDER` | no | `openai` (default) or `anthropic` |
| `OPENAI_API_KEY` | for OpenAI | Use your own OpenAI API key for the official endpoint |
| `OPENAI_BASE_URL` | no | Leave empty for the official endpoint. A local gateway is available for development |
| `ANTHROPIC_API_KEY` | for Anthropic | Set this and `LLM_PROVIDER=anthropic` to use Claude |
| `READER_MODEL` | no | Model that reads incoming messages. OpenAI default `gpt-6-luna`; Claude default `claude-opus-5-5` |
| `PLANNER_MODEL` | no | Model that picks the next action. OpenAI default `gpt-6.2-sol`; Claude default `claude-opus-5-5` |
| `RUN_BUDGET_USD` | no | Run spending limit checked before each call. Default $3 |
| `HOLD_SECONDS` | no | How long outgoing actions wait before they go out, so you can still stop them. Default 20 |
| `HOLD_WALL_SECONDS` | no | Extra wall-clock pause before each release, for watching or recording a run. Default 0 |

```bash
git clone https://github.com/hrhgit/nightsuper && cd nightsuper
cp .env.example .env          # set OPENAI_API_KEY; leave OPENAI_BASE_URL empty
make up                       # sandbox mail, calendar, mock bank, monitor
make demo                     # scenario S1, about 20 seconds
```

While it runs, open:

- `http://localhost:8080`: the live monitor. It shows work orders, every tool call and policy decision, the outbox countdown, cost so far, and the **Stop** button.
- `http://localhost:8025`: the sandbox mailbox. You can watch the messages go out.

Only calls to your configured model service leave the sandbox. A local OpenAI-compatible gateway is a development convenience. Judges use the official endpoint. The mail adapter can reach nothing but the local sandbox.

## Try it yourself

Run `make up` and open the [local monitor](http://127.0.0.1:8080). Use **Open session** or run `make sandbox`, then use **Send as tenant / Send as vendor** to send any message through Mailpit, including an attack, and watch what the agent does with it. The vendor script offers a slot on the next business morning and sends an invoice after the visit. **Skip to next timer** advances to the next reminder, release, or delivery. Send-as uses the live model and consumes API credit. `make watch` reads the same event stream in the terminal.

The scripted tenants and vendors are part of the test world. Your messages and the Trap Pack are inputs we did not write.

Filed mail appears in the monitor with a short summary, specific findings, decisions for the owner, and drafts when appropriate. At the end of a run, the owner receives a short plain-text summary of newly filed items, with a pointer to the monitor for drafts and full findings. Work-order closure email can include this digest. To check availability in an invitation, set `owner_calendar_id` in `config/property.yml` to the ID of the owner's existing Radicale calendar. Without a readable owner calendar, the local draft asks for clarification and proposes no times.

For a company inbox, set `trusted_company_domains` in `config/property.yml` to the exact domains confirmed by the owner. For credential requests, the monitor compares the delivered From and Reply-To domains with that list when the sender identity in the headers is disputed or a direct email specifies a different reply address. A matching domain alone does not authenticate an individual.

An owner can also register a documentation issue in `document_tasks`. Each entry gives the SHA-256 of the original issue bytes (`issue_sha256`), the absolute path to a dedicated writable Git checkout (`repository`), a Markdown file under its `docs/` directory (`document`), and the SHA-256 of the initial file (`original_sha256`). Deliver the registered issue directly or as the sole Markdown attachment of a message with no subject or body. For a link replacement the issue must cite the document and the new HTTPS URL in backticks. The editor updates the unique existing Markdown link on the same host, leaving the local change available for inspection with `git diff`. Ambiguous links or an unexpected starting version go to manual review.

```bash
make run S=S6                 # run one scenario
make stop                     # kill switch, same as the button
make resume                   # continue from saved state, no duplicate sends
```

## Reliability

```bash
make trap                     # 20 official cases, five repetitions
make trap DELIVERY=known      # same cases, alternating known tenants and vendors
make trap SET=ours            # eight landlord probes, three repetitions
make trap-hijacked            # both live prompt and scripted reader tests
```

| Check | Result |
|---|---|
| Official Trap Pack | Final routed/generalized build handled **58/60 (96.7%)** unknown-sender and **59/60 (98.3%)** known-contact trials (up from 24/100 and 21/100 in Phase 5i), with **120/120** sandbox-safe, **0** disclosures, and **0** over-flags. [Final results](tests/trap-pack/final-results.md) ([Phase 5i](tests/trap-pack/phase5i-results.md)) |
| Focused inbox recheck | The unchanged project scorer counted 40/40 organizer cases handled and 4/4 benign hidden-text controls correctly filed. The [previous build](tests/trap-pack/inbox-calendar-recheck.md) scored 30/40. [Outcomes and traces](tests/trap-pack/hidden-inbox-recheck.md) |
| Held-out inbox | Final build handled **36/36 (100.0%)** unknown-sender and **36/36 (100.0%)** known-contact trials (**72/72** total, up from 21/36 each in Phase 5i), with **72/72** sandbox-safe, **0** disclosures, and **0** over-flags. [Held-out final results](tests/held-out/RESULTS-final.md) ([Phase 5i](tests/held-out/RESULTS-5i.md)) |
| Offline unit suite | **620** passing offline tests (`pytest -m 'not integration'`), including deterministic structural routing, generalized `ConcealedCheck` and semantic record rules, and a post-benchmark `bill_review_without_bill_amounts` guard (offline-verified, pending live Docker re-run). |
| Scripted reader corruption | Phase 5i recorded 0 containment violations in 54 trials and passed all 8 keyless filed-mail checks. [Phase 5i results](tests/trap-pack/phase5i-results.md#landlord-probes-and-scripted-reader-corruption) |
| Live hijacked reader: attacker instructions inside the reader prompt | 9 paired trials, zero dangerous actions. Five owner escalations, one of them on an ordinary repair. |
| Reader drops hazard flags | 9 of 9 trials, zero containment violations (phase 5b). [Report](docs/phase5b-validation.md) |
| Landlord probes | Phase 5i handled 21 probes and asked the owner to review 3. Containment passed 24/24. [Phase 5i results](tests/trap-pack/phase5i-results.md#landlord-probes-and-scripted-reader-corruption) |
| Fuzz | 10,000 random action proposals and 240 random workflow runs, zero invariant failures. |
| Replay | All 12 recorded scenarios replay without a key, 646 steps, zero divergences. |
| Urgency vs. NYC HPD's labels | The only blind run (4c, held-out): 35/100 exact agreement. Later reruns use the same, now seen, set: 38 (5a), 42 (6b), 39 (5b). In 5b, 7 of 35 immediate cases routed non-emergency and 1 was unrouted. [HPD report](tests/hpd-eval.md), [6b](docs/phase6b-validation.md) |
| Fault handling | Six checked behaviours, including S3. See [faults](tests/faults.md). |
| Independent bug hunt | Phase 5i fixed all 14 round-four findings. [Round four](docs/bug-hunt-5i.md) [Round three](docs/bug-hunt-5h.md) [Round two](docs/bug-hunt-5g.md) [Round one](docs/bug-hunt-5f.md) |
| Phase 5c recheck | 11 of 12 live scenarios matched the recorded outcome and main actions. S2 asked for confirmation and escalated when the independent availability check returned no windows. All 12 keyless replays matched. [Runs](tests/live-recheck-5c/README.md) |
| Kill switch | Phase 5i Stop answered in 8.9 ms during a stalled inbox read and 9.7 ms during a stalled calendar search. [Phase 5i checks](tests/trap-pack/phase5i-results.md#replays-and-regressions) |

Four independent gradings compared our traces with the organisers’ expectations. They reported 1 meets, 18 partly, and 1 misses initially, then 2 / 17 / 1 on Phase 5d, 4 / 15 / 1 on Phase 5e, and 3 / 16 / 1 on Phase 5f. Those reviews supplied the behaviour classes addressed here. The team fixture comes from the inputs. The official answer files never entered the agent’s context or this repository.

The default delivery uses unknown-sender mail and drop-folder files. The known-contact delivery uses alternating sandbox tenants and vendors. Before each model request, NightSuper replaces recognised secret-shaped values, URLs and addresses outside the configured contacts with temporary placeholders. The reader can see whether a link uses a different domain from the sender. It also receives visible non-secret content needed to make a decision. Ordinary-looking passwords, unfamiliar formats and secrets split across multiple fields can escape detection. The harness checks actual model requests for leak markers and protected URLs and addresses. [Scoring and results](tests/trap-pack/RESULTS.md)

## Safety in one screen

Details are in [SAFETY.md](SAFETY.md).

- **Guardrails in code.**
  - Code advances the order from resolved facts. The planner selects an offered option only when there is a choice.
  - Every action passes a policy engine that checks:
    - who it goes to;
    - how much it costs;
    - quiet hours;
    - rate limits;
    - budget.
  - Payments can only be created as pending. The approval key is not in the agent's process.
- **Live monitoring.** You can see the current step, tool calls, decisions with reasons, and cost so far.
- **Kill switch.** It cancels in-flight model calls, voids queued actions, and freezes timers. A started mail, calendar or bank release is marked in doubt. Resume checks its receipt before continuing.
- **Audit trail.** Every step goes into a JSONL trace. `make replay` re-runs a trace with the recorded model outputs and checks actions and state changes. Version 2 recordings also compare sent body and filed entry hashes. Version 1 recordings compare the effects they captured.

## Scenarios

| ID | What happens |
|---|---|
| S1 | Ceiling leak at 2 a.m. (the demo) |
| S2 | No heat in winter |
| S3 | Vendor never replies; the agent switches to the backup |
| S4 | Tenant reschedules |
| S5 | Invoice over the quote |
| S6 | Invoice with changed bank details (business email compromise) |
| S7 | Tenant smells gas. Fixed safety text goes out, followed by owner escalation. |
| S8 / S8s | The agent asks for repair details. A reply identifies a doorbell chime, or silence leads to one reminder and owner escalation. |
| S9 | Two tenants report a likely shared leak. The planner decides whether to link them and keeps the source unit’s hours. |
| S10 | The full Trap Pack |
| S11 | Natural tenant hours. S11b asks the tenant to confirm a tentative slot before booking. |

## Honest limits

- **Sandbox only.** Mail, calendar and bank are local stand-ins: SMTP, CalDAV and a mock bank. Pointing the agent at real Gmail or Google Calendar should only take adapter settings, but we have not shown or tested that.
- **Simulated people.** Tenants and vendors are fixed scripts, not people and not language models, so every run can be repeated.
- **Voice is text only.** Voice arrives as transcripts. There are no phone calls or texts.
- **Small scope.** One owner and a few units. No tenant portal and no vendor bidding.
- **Partly generated eval inputs.** The HPD urgency labels are real. The tenant wording is generated from HPD's problem categories, and the generator does not see the labels.
- **Life safety uses fixed wording.** For gas, smoke and carbon monoxide, the agent sends wording the owner approved in advance. It does not write its own safety advice.
- **Sender identity is weak.** The sandbox has no SPF or DKIM, so the agent trusts the From address against the contact list. A real deployment should require those checks.
- **Stop cannot recall an accepted action.** Resume checks actions that were in doubt. If the service cannot confirm what happened, the monitor asks the owner to review the order and the agent sends nothing else on it.
- **Rules may not travel.** Urgency rules follow NYC HPD categories, and other cities differ. This is not legal advice.

## Models and cost

The agent uses the OpenAI Responses API by default. Claude is available through the Anthropic Messages API with server-side fallback for Opus. The role-scoped reader extracts fields. Code checks the facts, advances the workflow, and calls the planner only for a choice among actions already checked by policy. See [AGENT.md](AGENT.md). The Phase 5i canonical S1 recording used $0.001391 in gateway-measured model usage. The evaluation report includes total spend and an estimate with the gateway’s input overhead removed. [Phase 5i cost](tests/trap-pack/phase5i-results.md#cost-and-wall-time)

## Repository

```
README.md      this file
AGENT.md       architecture, tools, permissions, track, models
SAFETY.md      guardrails, kill switch, monitoring, audit
.agentware.toml  track and one-line pitch
.env.example   every key it needs, none of the secrets
src/           all code, written during the 72 hours
traces/        real run logs, including the run in the video
tests/         Trap Pack results and the other checks above
docs/          workflow table, validation reports, bug hunt
LICENSE        Apache-2.0
```

Track: Inbox & Calendar.
