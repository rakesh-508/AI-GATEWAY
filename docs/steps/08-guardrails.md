# Step 8: Guardrails (M5)

Three checks protect every request: **PII redaction**, **blocked topics**, and **JSON-schema output validation with one repair try**.

## Where they run

```
request → rate limit → budget → BLOCKED TOPICS → PII REDACTION → router → fallback → provider
                                                                                  ↓
                                                    answer ← JSON SCHEMA CHECK (+1 repair) ←
```

- **Blocked topics run before PII.** A topic like "phone number" must see the user's real words, not `[PHONE_1]`.
- **PII runs last before routing.** Everything after it (providers, fallback, cache, traces) only ever sees redacted text.
- **The schema check runs after the answer arrives.** It is the only guardrail on the way back.

## 1. PII redaction: [guardrails/pii.py](../../backend/src/tomato/gateway/guardrails/pii.py)

| Type | Rule |
|---|---|
| EMAIL | `name@domain.tld`; `name[at]domain[dot]com`; and `name dot x at gmail dot com`, but **only for known mail providers** |
| GSTIN | 15 characters, e.g. `29ABCPK1234L1Z5`. It contains a PAN, so it is hidden whole. |
| AADHAAR | 12 digits starting 2–9, optionally grouped 4-4-4, with a **valid Verhoeff checksum** |
| PAN | `AAAAA9999A`, where the 4th letter is a real holder type (P, C, H, F, A, T, B, L, J, G) |
| PHONE | Optional +91 / 91 / 0, then 10 digits starting 6–9 |

- **Order matters:** longer things that contain shorter ones go first (a GSTIN contains a PAN).
- **Numbered labels:** `[PHONE_1]`, `[PHONE_2]`. The same value always gets the same label within one request, across all messages, so `+91 98765 43210` and `9876543210` are both `[PHONE_1]`. The model can still say "the second number".
- **Every role and location is checked:** system, user, assistant and tool messages; string content and text parts; and tool-call arguments.
- **Devanagari digits** (९८७६५४३२१०) count as digits. Numbers and emails in Hindi words came later: see [Step 21](21-hindi-pii.md).
- **Header:** `X-Tomato-Pii-Redacted: phone=2, email=1`. It shows counts only, never the values.

**Trade-offs**
- We prefer over-redacting to leaking.
- The checksum stops us hiding random 12-digit tracking ids. 9 in 10 random numbers fail the check, and a real Aadhaar always passes.
- **Known gap:** company emails written in words ("ravi at mycompany dot com"). The upgrade is an NER detector (e.g. Presidio) in the trace worker, off the hot path.

## 2. Blocked topics: [guardrails/topics.py](../../backend/src/tomato/gateway/guardrails/topics.py)

- `team.blocked_topics` (e.g. `["crypto", "stock tips"]`) are matched as whole words, in any case, with flexible spacing and a simple plural.
  - "cryptos" → blocked.
  - "cryptography" → allowed.
- **Only `role: user` text is checked.**
  - The system prompt is the developer's own words ("never discuss crypto").
  - A tool result like "paid via crypto wallet" must not block a refund.
- A match returns **400** `invalid_request_error` / `blocked_topic`. No provider is called, so it costs ₹0.
- **Trade-off:** keywords miss paraphrases ("bitcoin"). The upgrade is meaning-based matching with the Step 10 embeddings.

## 3. JSON-schema validation: [guardrails/schema.py](../../backend/src/tomato/gateway/guardrails/schema.py)

This applies when the app sends `response_format` of type `json_object` or `json_schema`:

| What happens | Result | Header |
|---|---|---|
| The answer is valid | returned | `X-Tomato-Schema: valid` |
| The answer is bad, so we send the model **its own answer plus the exact error** and ask once for a fix; the fix is valid | the fixed answer | `X-Tomato-Schema: repaired` |
| The fix is still bad | **502** `schema_validation_failed`. The app never gets bad JSON. | |

- **The same model is asked first** for the repair, then the usual fallbacks.
- **Both tries are charged.** `X-Tomato-Cost-Inr` is the sum of both.
- **Only one retry:** a model that failed twice rarely succeeds on a third try, and each try costs time and money.
- **Streams are not checked:** the chunks were already sent before we could see the whole answer.
- **A broken schema from the app** (an invalid JSON Schema) doesn't block the answer. It isn't the model's fault.

## Design

- **Chain of Responsibility:** `BlockedTopicCheck` and `PiiRedactionCheck` are links in the same pre-call chain as the rate limit and budget checks.
- **Open/closed:** a new PII type is one more `PiiPattern`.
- **RequestContext** carries per-request facts (PII counts) to the response headers, and later to traces.

## Tests

- `test_pii.py`: the P/A/N/E/M/X/L cases from the PII test list.
- `test_blocked_topics.py`.
- `test_schema_validation.py`.
- Total: **180 passed, 1 xfailed**. The xfail is the known company-email gap.

## Interview lines

- **PII:** "Patterns run before any provider call and before logging, with an Aadhaar checksum to avoid false hits. Labels are numbered and stay consistent within a request."
- **Topics:** "Topics are matched as whole words, on user text only, before redaction. A blocked request costs ₹0."
- **Schema:** "We validate with JSON Schema. If the output is invalid, we give the model one repair try with the exact error. If it's still invalid, the app gets a 502, never bad JSON."
