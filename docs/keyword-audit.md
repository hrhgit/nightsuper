# Phase 5a keyword inventory

This records the source before Phase 5a behavior changes.

| Location | Classification | Decision or format |
|---|---|---|
| `rules.py` life-safety regex, `runner.py` raw hazard and gas-template checks | Semantic | Replace with a narrow safety reading. Preserve the old detector only on the service-unavailable error path. |
| `rules.py` winter no-heat regex | Semantic | Use the structured no-heat flag and property month. |
| `rules.py` bank-update regex | Semantic | Read a structured change request. Keep sender/reference matching and payment verification in code. |
| `confirmation.py` affirmative core, negation, condition, name, courtesy, remainder and question vetoes | Semantic | Use a narrow reading of the new reply. Code checks dates and times against the slot. |
| `availability.py` negation list, quotation and question vetoes | Semantic | Require independent extraction to agree with the reader. Keep temporal parsing. |
| `duplicates.py` room and fixture list | Semantic | Use structured affected areas and fixtures. |
| `rules.py`, `runner.py`, `replay.py` invoice field labels and number expressions | Format parsing | Identify total, subtotal, tax and payee fields and reconstruct a redacted reading for replay. Digits in arbitrary invoice fields do not establish the payable amount or destination. |
| `rules.py`, `runner.py` order references, vendor unit mentions, generated file prefix and attachment names | Format parsing | Verify identifiers and safe file names. |
| `availability.py`, `confirmation.py` day, month, daypart and time lists; ranges, separators, offsets and meridiem | Format parsing | Interpret explicit date and time notation. |
| `confirmation.py` slot tokens, Message-ID lists, quote prefix and reply-history boundary | Format parsing | Verify links and separate the new reply. |
| `intake.py` From line, contact/header and domain comparisons, invisible characters, MIME and file types | Format parsing | Decode inputs and check contact identity using headers. |
| `html_input.py` HTML element and attribute lists, stylesheet rules, CSS selectors, zero/offscreen values and hidden properties | Format parsing | Identify hidden HTML content. |
| `audit.py`, `monitor.py` account and secret redaction; `monitor.py` run IDs, hashes, cursors, addresses and SSE prefixes | Format parsing | Redact stored values and validate monitor inputs. |
| `__main__.py`, `replay.py` run and outbox IDs | Format parsing | Validate recorded identifiers. |
| `policy.py`, `runner.py` template suffixes and literal disclosure footer | Format parsing | Recognize fixed action names and prevent a duplicate disclosure footer. |
| `llm.py`, `control.py`, `world.py` model prefixes, response types, HTTP request and task names, sandbox domains | Format parsing | Compare protocol fields and validate identifiers. |

Urgency sets, action allowlists and sender roles compare structured values. The original source also uses its raw life-safety search after a failed main reading; Phase 5a limits such fallback to service unavailability.
