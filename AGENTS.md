# AGENTS.md

## Harness

- Do not decide what a message means with keyword or regex word lists. Use the model's structured output for meaning, and have code check those structured fields deterministically. Regex is fine for pure format parsing: IDs, tokens, mail headers, dates and times, amounts.
- When a safety check must not depend on a single model reading, add an independent narrow model check and combine the two conservatively, instead of falling back to keywords. Keywords are allowed only as a last resort when the model cannot be reached.
- Steps the rules fully determine are executed by code, not inferred by the model. That covers the next action, the template and recipient, deadlines and timers, and amount and date checks. The model reads what messages mean, and makes the choices that need judgement among legal options that code lists. Do not hand a deterministic decision to the model just to make the system look more agentic.
- A validator rejects only malformed model output. When a reading is incomplete or inconsistent and code can settle it in the safe direction, code normalises it and records that it did, so the reading is not discarded together with its hazard flags.
- Fix evaluation failures for the whole class of input, never for the specific test case: no branches keyed to file names, case IDs, sites, particular strings or page layouts, and never use expected answers. Show the fix generalises with self-made examples outside the benchmark and at least one negative example that must not trigger.
