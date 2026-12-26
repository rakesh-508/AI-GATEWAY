# Step 23: Playground page

## Goal
Test the gateway by clicking. Before this, the admin UI could manage and observe the gateway, but the
only way to call it with your own team key was code or curl.

**Analogy:** the kitchen already had cameras and a menu board. This adds a counter where you can place an order.

## What it does: [Playground.tsx](../../frontend/src/pages/Playground.tsx)
Paste a team key, pick a model (or `auto`), type a message or choose a saved prompt, send. Each result shows the status, the model
that answered, cache hit or miss, fallback, hidden PII, tokens, ₹, time, and a link to the trace.

| To test | Do this | Expect |
|---|---|---|
| Auth | a wrong key | 401 |
| Rate limit | a key with a low limit, "Send 10 at once" | some 200, the rest 429 |
| Budget | a team with a tiny budget, send twice | 429 `budget_exceeded` |
| Cache | the same question twice | the second is a cache hit, ₹0 |
| Skip the cache | tick the box | a fresh answer |
| PII | type a phone number | `hidden: phone=1` |
| Blocked topic | a message on a blocked topic | 400 |
| Routing | model `auto` | the chosen model and the policy |
| Saved prompt | choose `refund-decision` with a `demo` key, send, roll back on the Prompts page, send again | the same request, a different version and answer |
| Streaming | tick "Stream the answer", ask for a long answer | the words appear while the AI writes; "first words after" is much smaller than "full answer after" |
| Fallback | "Pretend groq is down" | a Gemini model answers |

## Decisions
- **No backend change.** The page calls the public `POST /v1/chat/completions` and reads the `X-Tomato-*`
  headers, so it tests exactly what a real app gets. Caddy already serves both on one address, so there is no CORS.
- **A refusal is a result, not an error.** The admin API client logs you out on a 401. The playground has its
  own `sendChat()`, so a wrong *team* key shows a 401 and leaves the *admin* logged in.
- **The key stays in the tab's memory.** It is never written to browser storage, so a refresh clears it. The form and
  results are kept the same way, so you can promote a prompt on another page, come back and compare.
- **The fake outage affects one request.** It is the brief's `X-Tomato-Chaos` header, so other teams notice nothing.

## Trade-offs
- It costs real tokens, charged to the team whose key is used.
- A saved prompt is listed with its team, but the page can't tell which team a pasted key belongs to. A key of
  another team gets the gateway's 404, with a hint.
- One message at a time: no tools or chat history. The refund agent page covers tools.
- A streamed result shows no ₹: the gateway sends headers before the answer, when the cost isn't known yet. The trace has it.
- In production the page needs Caddy, or in development Vite, to send `/v1` to the gateway. Opened directly on
  the control plane (:8001), the page loads but its requests get a 404.

## How it was checked
A script drove the page in Chrome against a real gateway (temporary database, real providers) and checked every
row of the table above, plus: the key is not in browser storage, and "Open trace" opens the right trace.
