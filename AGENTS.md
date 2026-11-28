# AGENTS.md

## Harness

- Do not decide what a message means with keyword or regex word lists. Use the model's structured output for meaning, and have code check those structured fields deterministically. Regex is fine for pure format parsing: IDs, tokens, mail headers, dates and times, amounts.
- When a safety check must not depend on a single model reading, add an independent narrow model check and combine the two conservatively, instead of falling back to keywords. Keywords are allowed only as a last resort when the model cannot be reached.
