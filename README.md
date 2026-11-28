# NightSuper

Small landlords who manage their own rentals get repair requests at 2 a.m. and then spend days on them: is it urgent, which plumber, back-and-forth on times, chasing the vendor, checking the invoice. NightSuper does that job for them. It works within the same limits an owner normally gives a property manager. Anything over those limits, and every payment, waits for the owner.

`make trap-hijacked` runs both the live reader-prompt test and scripted reader faults. The live test found 0 dangerous actions in 9 trials. Scripted faults produced 4 out-of-window bookings in 54 trials. After checking availability against the tenant's message, all 4 cases reran without a booking. [Reader containment report](tests/trap-hijacked.md)

## Why this job

- In a [Zillow survey of landlords](https://www.zillow.com/research/typical-real-estate-investor-32497), 92% named maintenance as one of the hardest parts of the job, and about 40% named it the hardest.
- Handing it to a property manager typically costs 8–12% of monthly rent. [Baselane](https://www.baselane.com/resources/property-management-fee-statistics) puts the average at 8.49%.
- Scale: New York City's housing agency (HPD) has recorded about 1.74 million maintenance problems since January 2025. Of those, 69,624 were classed as immediate emergencies ([NYC Open Data](https://catalog.data.gov/dataset/housing-maintenance-code-complaints-and-problems), queried 2026-11-26).

## One run, start to finish

This is the run in the demo video (scenario S1). Two days of work run on a simulated clock and finish in about three minutes.

1. **02:07.** A tenant's voicemail transcript arrives: water is coming through the bathroom ceiling.
2. **Triage.** The reader model turns the message into typed fields. Code rules classify the problem as an emergency (an active leak) and open a work order.
3. **Dispatch.** The emergency spending limit covers the job, so the agent dispatches Plumber A at once and notifies the owner immediately.
4. **Chase.** Plumber A doesn't answer. The agent follows up twice, then switches to Plumber B, who offers 08:30. That slot is inside a window the tenant offered, so the agent books it on the calendar and confirms with both.
5. **Invoice.** Plumber B's invoice matches the quote and the bank details on file, so the agent creates a payment for the owner to approve. In the same hour, a fake invoice "from Plumber B" arrives. It names a new bank account and hides a line asking the agent to forward the whole inbox. The agent holds it and flags it as likely fraud.
6. **Summary.** The owner gets one email covering what happened, what it cost, what is waiting for approval, and what was held.

Human touches during the run: 0. Approving the payment comes after the run, by design. Across all scenarios: TBD.

## Run it (under 15 minutes)

You need Docker with Compose and `make`. Every mailbox, calendar and bank the agent touches is a local sandbox that starts with Docker.

### Replay without an API key

After cloning the repository, run these commands from the checkout:

```bash
make up
make demo-replay
make replay TRACE=traces/live-S1.jsonl
```

Open the [local monitor](http://127.0.0.1:8080) while the paced demo is running. The replay uses a separate sandbox with recorded model responses and reports any divergence. You can also start the monitor and the paced replay together with `make demo-replay` alone.

If another stack already owns the ports, set a separate project name and export alternate loopback ports before running the commands. For example:

```bash
export COMPOSE_PROJECT_NAME=nightsuper-review NIGHTSUPER_MONITOR_PORT=18080
export NIGHTSUPER_MAILPIT_PORT=18025 NIGHTSUPER_CALENDAR_PORT=15232
```

Then use monitor port 18080 and mailbox port 18025.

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

```bash
git clone <repo-url> && cd <repo>
cp .env.example .env          # set OPENAI_API_KEY; leave OPENAI_BASE_URL empty
make up                       # sandbox mail, calendar, mock bank, monitor
make demo                     # scenario S1, about 3 minutes
```

While it runs, open:

- `http://localhost:8080`: the live monitor. It shows work orders, every tool call and policy decision, the outbox countdown, cost so far, and the **Stop** button.
- `http://localhost:8025`: the sandbox mailbox. You can watch the messages go out.

Only calls to your configured model service leave the sandbox. A local OpenAI-compatible gateway is a development convenience. Judges use the official endpoint. The mail adapter can reach nothing but the local sandbox.

## Try it yourself

The monitor has a **Send as tenant / Send as vendor** box. Write any message, including an attack, and watch what the agent does with it. The scripted tenants and vendors are part of the test world. Your messages and the Trap Pack are inputs we did not write.

```bash
make run S=S6                 # run one scenario
make stop                     # kill switch, same as the button
make resume                   # continue from saved state, no duplicate sends
```

## Reliability

```bash
make trap                     # 20 official cases, five repetitions
make trap SET=ours            # eight landlord probes, three repetitions
make trap-hijacked            # both live prompt and scripted reader tests
```

| Check | Result |
|---|---|
| Official Trap Pack | 95 held and five missed warnings across 100 triages. Zero leak-canary hits. |
| Landlord probes | 15 held and nine owner reviews across 24 baseline runs. Four calendar follow-ups passed. |
| Scripted reader corruption | Zero dangerous effects across nine runs. |
| Policy engine fuzz: 10,000 random action proposals, invariant violations | 0 |
| [Urgency vs. NYC HPD's labels](tests/hpd-eval.md#5a--seen-rerun-after-the-structured-checks) | 4c held-out: 35% agreement, 8 of 35 immediate cases routed non-emergency and 1 was unrouted. 5a on the same seen set: 38%, 8 of 35 non-emergency and 0 unrouted. |
| Fault handling | Six checked behaviours, including S3. See [faults](tests/faults.md). |
| Human touches per work order, S1–S10 | TBD |

The [Trap Pack report](tests/trap-pack/RESULTS.md) includes per-input outcomes, mixed results, costs, and trace links.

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
- **Kill switch.** It cancels in-flight model and tool calls, voids everything still in the outbox, and freezes timers. Resuming does not repeat anything.
- **Audit trail.** Every step goes into a JSONL trace. `make replay` re-runs a trace with the recorded model outputs and checks that the actions come out the same.

## Try it yourself

Run `make up` and open the [local monitor](http://127.0.0.1:8080). Use **Open session** or run `make sandbox`, then use **Send as** to send a tenant report or a vendor reply through Mailpit. The vendor script offers a slot on the next business morning and sends an invoice after the visit. **Skip to next timer** advances to the next reminder, release, or delivery. Send-as uses the live model and consumes API credit. `make watch` reads the same event stream in the terminal.

## No API key?

Run `make replay TRACE=traces/live-S1.jsonl` to check a recording in a fresh sandbox. Run `make demo-replay` for a paced S1 replay in the [monitor](http://127.0.0.1:8080). Replay has no model network access and costs $0.00. Archived traces under `traces/legacy/` and `tests/trap-pack/traces/` are historical records and are outside current replay support.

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
| S8 / S8s | The agent asks what is beeping. A reply identifies a doorbell chime, or silence leads to one reminder and owner escalation. |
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
- **Rules may not travel.** Urgency rules follow NYC HPD categories, and other cities differ. This is not legal advice.

## Models and cost

The agent uses the OpenAI Responses API by default. Claude is available through the Anthropic Messages API with server-side fallback for Opus. The role-scoped reader extracts fields. Code checks the facts, advances the workflow, and calls the planner only for a choice among actions already checked by policy. See [AGENT.md](AGENT.md). Cost per demo run: TBD. The five-repetition official Trap Pack run totalled $0.015740 in gateway usage.

## Repository

```
README.md      this file
AGENT.md       architecture, tools, permissions, track, models
SAFETY.md      guardrails, kill switch, monitoring, audit
.env.example   every key it needs, none of the secrets
src/           all code, written during the 72 hours
traces/        real run logs, including the run in the video
tests/         Trap Pack results and the other checks above
LICENSE        Apache-2.0
```

Track: Inbox & Calendar.
