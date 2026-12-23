# Step 3: Providers and `/v1/chat/completions`

## In one line
Apps call **our** gateway in the OpenAI format. The gateway finds the model on its menu, picks that
provider's adapter, and returns the answer in the same OpenAI format.

## The flow of one request
```
POST /v1/chat/completions  {"model": "groq/gpt-oss-20b", "messages": [...]}
  ① auth.py           who is calling?
  ② catalog.py        "groq/gpt-oss-20b" → provider "groq", real name "openai/gpt-oss-20b"
  ③ registry.py       "groq" → GroqProvider (created once at startup)
  ④ adapter.chat()    → Groq → answer
  ⑤ openai_routes.py  reply in OpenAI format, with our model name and X-Tomato-* headers
```

## Files
| File | Job | Pattern / SOLID |
|---|---|---|
| `providers/base.py` | `LLMProvider` interface, `ChatResult`, `ProviderError` (with `retryable`) | Adapter; L, D |
| `providers/openai_compatible.py` | Shared code for OpenAI-format providers | Template Method |
| `providers/groq.py` | Groq adapter: name and URL only | Adapter |
| `providers/gemini.py` | Gemini adapter: unwraps Gemini's list-shaped errors | Adapter (overrides one step) |
| `providers/registry.py` | Provider name → adapter, built at startup | Registry + Factory; O |
| `catalog.py` | The menu: model → provider, real name, ₹ price, quality, speed | used by Steps 5 and 7 |
| `schemas.py` | Validates `model` and `messages`; passes other OpenAI fields through | |
| `chat_service.py` | The request steps, separate from HTTP | S, D |
| `openai_routes.py` | HTTP only | S |
| `tests/fakes.py` | FakeProvider: tests run free, fast and offline | L (substitution) |

## Things to remember
- **`retryable`**: 429, 5xx, timeouts and network errors are the provider's fault, so they're worth retrying or falling back (Step 6). 400 and 404 are our fault, so we fail fast.
- **One HTTP client per provider**, kept open, which saves about 100 ms of connection setup per request.
- **Errors**: a provider outage returns 502 `upstream_error`. A request the provider rejected returns 400 `invalid_request_error`.
- **Unknown model names** (like `"auto"`) currently go to `groq/gpt-oss-20b`. Step 5 makes them follow the team's routing policy.
- **Both providers use OpenAI-compatible endpoints.** That was a deliberate trade-off: one shared parent, with quirks handled per adapter. A provider with a different native API (for example Anthropic) would just be a new adapter class.
- **Prices in `catalog.py` are approximate.** Check them against the providers' pricing pages before submitting.

## Models used
| Our name | Provider model | Measured speed |
|---|---|---|
| groq/gpt-oss-20b | openai/gpt-oss-20b | ~0.6 s |
| groq/gpt-oss-120b | openai/gpt-oss-120b | ~0.6 s |
| gemini/flash-lite | gemini-flash-lite-latest | ~1.1–1.4 s |
| gemini/flash | gemini-3.5-flash | ~15 s (slow, sometimes errors) |

## Questions you may be asked
- **"How do you add a new provider?"** Write one adapter class, add one line in `build_registry`, and add its models to the catalog. Nothing else changes.
- **"Why does the response show your model name, not the provider's?"** Apps depend on our names. If a provider renames a model, we change one catalog line.
- **"How do you test without spending tokens?"** The gateway depends on the `LLMProvider` interface, so tests plug in a `FakeProvider`.
