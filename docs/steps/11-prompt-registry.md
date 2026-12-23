# Step 11: Prompt registry (M6, first half)

The brief's problem: *"Nobody knows which prompt version is live."* Apps hard-code prompt text, so changing it needs a deploy, and nobody knows what's running.

The fix: prompts live in a **registry**. They have **immutable versions** and one **LIVE pointer**, and promoting a version takes effect on the next request, with **no deploy**.

```
CONTROL PLANE  (new service, port 8001, admin token)         GATEWAY (port 8000, team keys)
  POST /api/prompts                 create "refund-decision"
  POST /api/prompts/{id}/versions   v1, v2, v3 … (never edited)
  POST /api/prompts/{id}/promote    live = v2 ──► Postgres + Redis pointer prompt:live:{team}:{name}
                                                                 │
  app sends: {"model": "auto", "prompt": {"id": "refund-decision",│"variables": {"order_id": "1042"}}}
                                                                 ▼
                                          1. live version?  Redis GET pointer (~0.3 ms), DB if missing
                                          2. its text?      in-process memory (versions never change)
                                          3. fill {{variables}} → messages → checks → cache → LLM
                                          4. X-Tomato-Prompt: refund-decision@v2, and the trace records it
```

## Request shape

This copies OpenAI's own stored-prompt shape:
```json
{"model": "auto",
 "prompt": {"id": "refund-decision", "version": "2", "variables": {"limit": 500, "order_id": "1042"}},
 "messages": [{"role": "user", "content": "optional extra turn, appended after the prompt"}]}
```

- **`version`:** a number to pin one version; leave it out (or send `"live"`) to use the live one.
- **Rendered messages come first**, then the request's own `messages`.
- **Settings:** the version's `params` (temperature, max_tokens, response_format, top_p, stop, seed) are defaults, and the request's own values win.
- **The model is not part of a prompt version.** The model stays with routing (team policy, `auto`), and the eval runner (Step 12) compares models separately.
- **`prompt` never reaches the provider:** it's our field, so `provider_payload()` excludes it.

## Order in the request flow

```
render prompt → rate limit → budget → blocked topics → PII → cache → router → LLM
```

Rendering happens **first**, so:
- the guardrails check the final text (PII inside variables is redacted);
- the cache key includes the rendered version text, so a new version means a new cache context and never an old version's answer;
- the trace records exactly what ran.

## Design decisions

| Decision | Why |
|---|---|
| **Versions are immutable** | Old eval results stay explainable ("v2 scored 82%" always means the same text). Versions can be cached in memory forever with no staleness. |
| **Promotion = moving a pointer** (`prompts.live_version` plus the Redis key) | Instant, no deploy. Rollback is the same action: promote an older version. |
| **An audit trail** (`prompt_promotions`) | Answers "who's live, since when, and why" (from → to, reason, time). |
| **Commit to the DB first, then set the Redis pointer.** A failed Redis set deletes the key. | The gateway falls back to the DB, so it never reads a pointer to an uncommitted version. |
| **A pointer refilled from the DB expires after 5 min** | A missed Redis update heals itself. |
| **Plain `{{name}}` replacement, not Jinja** | Templates are data edited in the UI and can't run code. Values are inserted once, so `{{x}}` inside a value stays text. |
| **Prompts are per team** (`UNIQUE(team_id, name)`) | A team key can only use its own team's prompts; another team gets 404. |
| **The control plane is a separate service** with an admin token | Admin work never slows the hot path. Team keys (`tmt_…`) can't use the admin API. With no `ADMIN_TOKEN` set, it's locked (503). |

## Tables (migration 0004)

- **`prompts`:** id, team_id, name (unique per team), description, **live_version**, created_at.
- **`prompt_versions`:** id, prompt_id, **version** (1, 2, 3…), messages (JSONB), variables (found automatically), params, notes, created_at.
- **`prompt_promotions`:** prompt_id, from_version, to_version, reason, created_at.
- **`traces`:** new columns `prompt_name` and `prompt_version`.

## Errors

| Case | Status | Code |
|---|---|---|
| A variable is missing | 400 | `prompt_variables_missing` (lists all of them) |
| Bad `prompt` shape or version | 400 | `invalid_prompt` |
| No such prompt (or another team's) | 404 | `prompt_not_found` |
| No such version | 404 | `version_not_found` |
| Nothing promoted yet | 404 | `prompt_not_live` |
| Neither `messages` nor `prompt` | 422 | |

## Files

- [prompts/templates.py](../../backend/src/tomato/prompts/templates.py): find variables, render, validate.
- [prompts/service.py](../../backend/src/tomato/prompts/service.py): `PromptService` (create, add_version, promote, history, resolve), shared by the control plane and the eval runner.
- [gateway/prompts.py](../../backend/src/tomato/gateway/prompts.py): `PromptResolver` (Redis pointer plus in-memory versions) and `apply_prompt`.
- [control_plane/](../../backend/src/tomato/control_plane/): the new service (`app.py`, admin auth in `deps.py`, `prompts_api.py`).

## Tests

`test_prompt_registry.py`, 35 tests:
- templates;
- admin auth;
- versions and promotion history;
- live, pinned and rollback;
- promotion takes effect on the next request without a restart;
- the Redis pointer is lost and the DB fallback works;
- every error case;
- another team can't use your prompt;
- PII in variables is redacted;
- the trace has the prompt version.

Suite: **249 passed, 1 xfailed**.

## Interview line

"Prompts are versioned and immutable, with one live pointer per prompt. Promote or rollback moves the pointer in Postgres and Redis, and the next request uses it, with no deploy. The gateway reads only the small pointer per request; version text is cached in memory forever because it never changes. Every trace records which prompt version answered."

## Live test (run 23 Dec 2026)

Three terminals, each in `backend/`:
1. Gateway on :8000.
2. Control plane on :8001: `uv run uvicorn tomato.control_plane.app:app --port 8001 --reload`.
3. Test commands.

The admin token is in `../.env` as `ADMIN_TOKEN=` (one line). Read it with:
```bash
ADMIN=$(grep ^ADMIN_TOKEN ../.env | cut -d= -f2 | tr -d '\r')
```

Result. The same request, before and after `promote 2`, with no restart:
```
Sure, we can issue a refund of up to Rs 500 for your cold order #1042.
x-tomato-prompt: refund-decision@v1
---
APPROVE Partial refund capped at 500
x-tomato-prompt: refund-decision@v2
---
history: [{1 → 2, "testing strict", 14:19:21}, {null → 1, "first release", 14:19:01}]
```

### Setup lessons (Windows / Git Bash)

- **Health check first:** `curl localhost:8000/healthz` and `:8001/healthz`. An empty reply means that service isn't running.
- **`admin_api: false`** means no `ADMIN_TOKEN` in `.env`, or the control plane wasn't restarted after adding it.
- **Exactly one `ADMIN_TOKEN=` line** (`grep -c "^ADMIN_TOKEN=" ../.env` → 1). Two lines made `$ADMIN` 65 characters long (two tokens and a line break), and the server answered `Invalid HTTP request received`.
- **`tr -d '\r'`:** `.env` can have Windows line endings, and a hidden `\r` breaks the header.
- **When appending to `.env`**, start with a newline (`printf '\nADMIN_TOKEN=%s\n' …`), so the new line doesn't join the last one.
