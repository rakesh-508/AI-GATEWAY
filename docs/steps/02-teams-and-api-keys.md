# Step 2: Database, teams and API keys

## What we built

- **Two database tables:** `teams` and `api_keys`, created by a versioned **migration** (Alembic).
- **API key creation:** random keys like `tmt_3fJ9...`. Only a **hash** of each key is stored.
- **Authentication:** every `/v1/...` request must send `Authorization: Bearer <key>`. The gateway turns the key into an `AuthContext` ("this is team X, with these limits").
- **The test hook `POST /api/eval/team`:** creates a team with one key and returns `{"api_key": "..."}`. It only exists when `ENABLE_EVAL_HOOKS=true`.
- **OpenAI-style errors:** `{"error": {"message", "type", "code"}}`.
- **`GET /v1/models`:** a protected endpoint for now. It proves auth works end to end, and Step 3 fills in the model list.
- **13 automated tests** that run against a real Postgres test database.

```
backend/
├── alembic.ini, migrations/          table changes, versioned
│   └── versions/0001_teams_and_api_keys.py
└── src/tomato/
    ├── shared/
    │   ├── db.py            connection pool + session factory
    │   ├── models.py        Team and ApiKey tables
    │   ├── security.py      generate and hash keys
    │   ├── repositories.py  all database queries (Repository pattern)
    │   ├── teams.py         TeamService: "a new team gets one key"
    │   └── errors.py        OpenAI-style error classes
    └── gateway/
        ├── auth.py          Authenticator: Bearer key → AuthContext
        ├── deps.py          dependency injection wiring
        ├── eval_hooks.py    POST /api/eval/team
        └── openai_routes.py GET /v1/models
```

## How a request is checked

```
GET /v1/models
Authorization: Bearer tmt_abc...
        │
        ▼
 require_auth (deps.py)
        │  header missing or not "Bearer ..."  →  401 missing_api_key / invalid_auth_header
        ▼
 Authenticator.authenticate (auth.py)
        │  sha256("tmt_abc...")  →  "9f2c..."
        ▼
 SqlApiKeyRepository.find_active_by_hash("9f2c...")
        │  SELECT ... FROM api_keys JOIN teams WHERE key_hash = '9f2c...' AND is_active
        │  not found  →  401 invalid_api_key
        ▼
 AuthContext(team_id, team_name, rpm_limit, budget_inr, blocked_topics, routing_policy)
        │
        ▼
 the endpoint runs, knowing exactly who is calling
```

## Each piece: why it exists, and what goes wrong without it

### 1. Teams and keys are separate tables

A **team** owns the budget, blocked topics and routing policy. A **key** belongs to one team and has its own rate limit. One team can have many keys, for example one per app.

**Why separate:** if one app leaks its key, you turn off just that key and the team's other apps keep working. The brief also asks for *"per-team budgets"* but *"per-key requests per minute"*, so the two settings must live in different places.

**Without it:** one key per team means a leak takes the whole team down, and you can't rate-limit apps separately.

### 2. Storing only a hash of the key

When a key is created, we show it **once** and store only `sha256(key)`. To check a request, we hash the key it sent and look the hash up.

**Without it:** anyone who sees the database (a backup, a log, a SQL mistake) gets working keys for every team and can spend their budgets.

**Why SHA-256 and not bcrypt?** bcrypt is deliberately slow, which protects short, guessable *passwords*. Our keys are 32 random bytes, so nobody can guess them however fast the hash is. A fast hash keeps the hot path fast, and it allows a direct index lookup.

**Why the `tmt_` prefix?** A leaked key is easy to recognise, and you can search code or logs for `tmt_`. GitHub secret scanning works the same way.

### 3. Migrations (Alembic)

A migration is a versioned script that changes the table structure, such as *0001: create teams and api_keys*. `alembic upgrade head` applies any that haven't run yet.

**Without it:** you'd change tables by hand on each machine and on the server. They drift apart, and a deploy breaks because production is missing a column. With migrations, the database structure is in git, reviewed and repeatable.

### 4. Repository pattern (`repositories.py`)

All SQL lives in repository classes, such as `SqlApiKeyRepository.find_active_by_hash()`. The rest of the code asks for data in plain terms and never writes queries.

**SOLID:**
- **Dependency inversion (D):** `Authenticator` and `TeamService` depend on the small `ApiKeyRepository` / `TeamRepository` **interfaces** (Python `Protocol`), not on SQLAlchemy.
- **Interface segregation (I):** each interface has only the methods its users need.

**Why it matters later:** in Step 7 we'll want to cache key lookups in memory, so the hot path doesn't hit Postgres on every request. We'll add a `CachedApiKeyRepository` that wraps the SQL one, using the **Decorator** pattern. `Authenticator` won't change at all, which is the **Open/closed** principle.

**Without it:** SQL spreads into endpoints and services, every change touches many files, and tests can't swap the database out.

### 5. Service layer (`TeamService`)

`TeamService.create_team_with_key()` holds the business rule *"a new team gets one key"*.

**Single responsibility (S):** the endpoint handles HTTP, the service handles the business rule, and the repository handles storage. The same service will serve the control plane's admin API later. We write the rule once and use it in two places.

### 6. Dependency injection (`deps.py`)

Endpoints declare what they need, for example `auth: AuthDep`, and FastAPI builds it for each request: session → repository → authenticator → `AuthContext`.

**Without it:** each endpoint would build its own objects. To change the key lookup (for example, adding the cache), you'd edit every endpoint.

### 7. Database sessions and connection pool

- **The engine (pool)** is created **once** when the app starts. It keeps connections open, because opening a new Postgres connection costs several milliseconds and that would add to every request.
- **The session** is one per request. If the request fails before `commit()`, everything is rolled back, so a half-created team can never be left behind.
- **The transaction boundary:** the endpoint calls `commit()`. Repositories only `flush()`, which sends the SQL without making it final.

### 8. OpenAI-style errors

Every error has the shape `{"error": {"message", "type", "code"}}`.

**Without it:** OpenAI SDKs and other tools can't read our errors and show something generic. The brief scores *"OpenAI compatibility"* and *"clear 429s"*. Step 7 adds `RateLimitError` and `BudgetExceededError` to the same family.

### 9. The test hook is behind a flag

`/api/eval/team` creates teams with no login. It's mounted only when `ENABLE_EVAL_HOOKS=true`. When the flag is off, the route doesn't exist (404).

**Without the flag:** anyone who finds your live URL could create keys and spend your provider credits.

## The data model so far

```
teams                                   api_keys
─────────────────────────               ─────────────────────────────
id              uuid  PK     1 ───< N   id           uuid  PK
name            text  unique            team_id      uuid  FK → teams.id (cascade delete)
budget_inr      numeric(12,4) null      name         text
token_budget    int   null              key_prefix   text   (e.g. "tmt_3fJ9ab", safe to show)
blocked_topics  jsonb ([])              key_hash     text   unique index (sha256)
routing_policy  text  ("cheapest")      rpm_limit    int    (60)
created_at      timestamptz             is_active    bool
                                        created_at   timestamptz
```

`null` budget means "no limit". Money uses `numeric`, never float, because floats round: `0.1 + 0.2 = 0.30000000000000004`.

## Things we decided not to do yet (and why)

- **Updating `last_used_at` on every request:** that's a database write on the hot path for every call. Usage will come from the trace pipeline (Step 9), off the hot path.
- **Caching key lookups:** right now each request does one indexed Postgres lookup, which is about 1 ms. We'll add an in-memory cache with a short TTL in Step 7, once we measure.

## Problem we hit: port 5432 was taken

Your machine also has Postgres 19 installed as a Windows service, and it was already using port 5432. Docker's Postgres now uses port **5433** on your machine (`docker-compose.yml`, `.env.example`). Inside Docker it is still 5432.

## Problem we hit: the key typed into /docs was never sent

The `/docs` page follows the OpenAPI standard, which says a plain header parameter named
`Authorization` must be ignored. So a key typed into that field was never sent, and the server replied
401 `missing_api_key`. The fix, in `deps.py`, declares the header as a **security scheme**
(`APIKeyHeader(name="Authorization")`). Now `/docs` shows an **Authorize** button and sends the header
correctly. curl and SDK clients were never affected.

## How to run it

```bash
docker compose up -d                      # Postgres (port 5433) + Redis
cd backend
uv run alembic upgrade head               # create or update the tables
uv run pytest                             # 13 tests, using a separate tomato_test database

# try it by hand
ENABLE_EVAL_HOOKS=true uv run uvicorn tomato.gateway.app:app --port 8000
curl -X POST localhost:8000/api/eval/team -H "Content-Type: application/json" -d '{"rpm": 10}'
curl localhost:8000/v1/models -H "Authorization: Bearer <the key you got>"
```

## Questions you may be asked

- **"How are API keys stored?"** Only as SHA-256 hashes. The plain key is shown once at creation. A database leak doesn't leak working keys.
- **"Why is the rate limit on the key but the budget on the team?"** The brief says so, and it makes sense: money belongs to the team, while traffic comes from individual apps, each with its own key.
- **"Is authentication on the hot path? How fast is it?"** Yes. It's one hash plus one indexed lookup that loads the key and its team together (a join, one round trip). We plan to add an in-memory cache with a short TTL in Step 7.
- **"How do you stop the test hooks being abused in production?"** They're behind the `ENABLE_EVAL_HOOKS` flag. When it's off, the routes don't exist.
