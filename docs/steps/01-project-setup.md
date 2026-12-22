# Step 1: Project setup

## What we built

```
AI-GATEWAY/
├── docker-compose.yml        Postgres (with pgvector) and Redis, for local development
├── .env.example              list of every setting the app needs, with no real secrets
├── .gitignore                keeps .env, virtualenvs and node_modules out of git
├── docs/
│   ├── ROADMAP.md            the full plan
│   └── steps/                one explanation file per step (this file)
└── backend/
    ├── pyproject.toml        Python project: dependencies, test settings
    ├── src/tomato/
    │   ├── shared/config.py  Settings class: reads environment variables
    │   └── gateway/app.py    the gateway app, with one endpoint: GET /healthz
    └── tests/test_health.py  first automated test
```

## Each piece: why it exists, and what goes wrong without it

### 1. Docker Compose for Postgres and Redis

**What it is:** one file that starts the database and Redis on any machine with one command: `docker compose up -d`.

**Why we need it:**
- **Postgres** stores everything that must last: teams, API keys, budgets, prompts and traces. We use the `pgvector` image because the semantic cache (Step 10) stores embeddings (lists of numbers) and must search them by similarity. pgvector adds that ability to Postgres, so we don't need a separate vector database.
- **Redis** is a very fast in-memory store. We use it for things that change on almost every request: rate-limit counters ("how many requests did this key send in the last minute?") and the trace queue.

**Without it:** everyone working on the project, the deployment server and the tests would all need Postgres and Redis installed by hand, with the same versions. "It works on my machine" bugs would follow.

**Why not store the rate-limit counters in Postgres too?**
Rate-limit counters are updated on every single request. Postgres writes to disk, while Redis keeps data in memory and is much faster for this. Fast checks keep the gateway's overhead low (the brief asks for p95 under 50 ms).

### 2. `.env.example` and `.gitignore`

**What it is:** `.env` holds the real secrets, such as provider API keys. It is listed in `.gitignore`, so git never commits it. `.env.example` lists the same setting names with empty values, so a new developer knows what to fill in.

**Without it:** API keys end up in the public GitHub repo. Bots scan GitHub for keys within minutes. The brief also checks this: *"No secrets in the repo or its history."* Once a secret is in git history, deleting the file doesn't remove it.

### 3. The settings class (`shared/config.py`)

**What it is:** one class that lists every setting, with its type and default value. Pydantic reads the values from environment variables or `.env` and checks them when the app starts.

**Without it:** code calls `os.getenv("SOMETHING")` in many places. Typos give `None` silently, values are always strings (so `"false"` counts as true), and nobody can see the full list of settings.

**SOLID:**
- **Single responsibility:** this file only knows how to load settings, nothing else.
- **Dependency inversion:** code receives a `Settings` object instead of reading the environment itself, so tests can pass in different settings.

### 4. The application factory (`create_app()` in `gateway/app.py`)

**What it is:** a function that builds and returns the FastAPI app. Instead of creating one global app at import time and attaching everything to it, we build it inside a function.

**Pattern:** **Factory**. The function hides how the app is put together.

**Without it:** tests share one global app and can affect each other. Later steps would add routers by importing a global object from everywhere, which creates import tangles.

### 5. `GET /healthz`

**What it is:** an endpoint that just says "I'm alive".

**Why:** Docker, the hosting platform and load balancers call it to decide whether the service is running and whether to restart it. Your live link must "work without you until 31 Jan", and health checks make automatic restarts possible.

### 6. Separate services that share one Python package

The brief asks for **multiple services**: gateway, control plane, trace worker and eval runner. We keep them in one Python package (`tomato`), with one sub-package each, and run each one as **its own process**.

- **Shared code** (settings, database models) is written once.
- **Separate processes** mean a slow eval job or a busy trace worker can never slow down the gateway's hot path.

**Without this split:** if traces were saved inside the gateway request, a slow database would make every LLM request slow. That breaks *"Async trace pipeline … never blocks a request."*

### 7. Python 3.12 (pinned)

Your machine has Python 3.15, but many libraries we need (database drivers, for example) publish ready-made builds for stable, widely used versions first. `uv` downloads Python 3.12 just for this project, so it doesn't affect anything else. The Docker image will use 3.12 too, so local and production match.

## How to run it

```bash
# 1. Start Postgres and Redis (Docker Desktop must be running)
docker compose up -d

# 2. Copy the settings file and add your keys
cp .env.example .env

# 3. Install Python dependencies and run the tests
cd backend
uv sync
uv run pytest

# 4. Start the gateway
uv run uvicorn tomato.gateway.app:app --reload --port 8000
# then open http://localhost:8000/healthz  and  http://localhost:8000/docs
```

## Questions you may be asked

- **"Why Postgres and Redis, and not just one?"** Postgres is for data that must last and be queried, such as teams, prompts and traces. Redis is for fast counters and queues that change on every request.
- **"Why pgvector and not a separate vector database?"** It's one less service to run and deploy. At our scale, Postgres with pgvector is fast enough, and the cache entries sit next to the team data they belong to.
- **"How do you keep secrets safe?"** They live only in `.env` locally, or in the host's secret settings in production. `.gitignore` blocks `.env`, and `.env.example` documents the names without values.
