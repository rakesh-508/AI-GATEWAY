# Step 4: Streaming (SSE) and tool calls

## In one line
With `"stream": true`, the gateway passes the provider's answer to the app **chunk by chunk** as it
arrives. Tool calls pass through unchanged, because the gateway forwards OpenAI fields it doesn't need.

## Streaming flow
```
Provider ──chunk──chunk──chunk──► GATEWAY ──chunk──chunk──chunk──► App
                                   │ for each chunk:
                                   │  • note usage (keep the LATEST value)
                                   │  • remove usage unless the app asked for it
                                   │  • put our model name on it
                                   └─ end: data: [DONE]
```

## The rules, and why
| Rule | Where | Why |
|---|---|---|
| Wait for the **first chunk** before sending 200 | `chat_service.open_stream` | Early failures (401/429/500) become proper HTTP errors. Step 6 can still fall back here. After the first chunk we're committed. |
| Always send `stream_options.include_usage = true` | `openai_compatible.stream` | Gemini sends no token count while streaming unless asked. Budgets need it. |
| Keep the **last** usage value, never add them | `chat_service._note_usage` | Gemini sends a running total on every chunk (14 → 30 → 54 → 76). Adding would overcharge about 3×. |
| Hide usage-only chunks and `usage` fields unless the app asked | `openai_routes._sse` | Matches OpenAI. Apps doing `chunk.choices[0]` would crash on an empty `choices`. |
| Failure mid-stream → error event, then `[DONE]` | `openai_routes._sse` | The 200 is already sent, so the status can't change. |
| `Cache-Control: no-cache`, `X-Accel-Buffering: no` | `openai_routes` | Stops proxies from holding chunks back. |

## Tool calls
```
Trip 1  app → question + tools        AI → finish_reason "tool_calls": run get_order(order_id="123")
        app runs get_order itself (the AI never runs code)
Trip 2  app → conversation + tool result   AI → "Order 123 was delivered, ₹499"
```
- No gateway code was needed. `ChatCompletionRequest` has `extra="allow"`, so `tools`, `tool_choice`, `tool_calls` and `role: "tool"` messages pass through as-is. This works for streaming too.
- **Gemini quirk:** tool calls carry `extra_content.google.thought_signature`. Apps must send the assistant message back unchanged.
  If the tool call came from another model (a chat that started on Groq, then fell back), Gemini would answer 400,
  so the Gemini adapter adds Google's placeholder signature. Found on 26 Dec, when Groq hit its limit mid-chat.

## Tests added (35 total)
- `test_streaming.py`: SSE shape, `[DONE]`, our model name, usage hidden or shown, running totals, errors before and during a stream.
- `test_provider_adapters.py`: the real Groq and Gemini adapters against `httpx.MockTransport` (a fake network). Covers SSE parsing, `include_usage`, Gemini's list-shaped errors, which errors are retryable, and timeouts.
- `test_chat_completions.py`: a tool-call conversation passes through unchanged.

## Questions you may be asked
- **"What happens if the provider fails halfway through a stream?"** We can't change the 200 anymore, so we send an OpenAI-style error event and then `[DONE]`. Fallback is only possible before the first chunk.
- **"How do you count tokens for a stream?"** We always request usage, watch chunks as they pass, and keep the latest value. Usage arrives at the end; Gemini sends running totals.
- **"Does the gateway run tools?"** No. The model asks, the app runs the tool, and the gateway just carries the messages.
