# Docker Deployment Guide

Full containerized deployment of the Stupa RAG chatbot: FastAPI API, embedded ChromaDB,
the Node/Playwright website crawler. Answers come from Amazon Bedrock (Ministral 3 8B) by
default, or from a local Ollama LLM with `LLM_PROVIDER=local` (section 4).

---

## 1. What runs where (container map)

| # | Container | Image | Role | Lifetime |
|---|-----------|-------|------|----------|
| 1 | `stupa-redis` | `redis` | Question-limit counters and usage stream (`chat_limits`) | long-running |
| 2 | `stupa-backend` | built from `Dockerfile` | FastAPI API on port 8000 **+ bundled crawler** | long-running |
| 3 | `stupa-ollama` | `ollama/ollama` | Local LLM (`qwen3.5:2b-q4_K_M`) on port 11434 — **`--profile ollama` only** | long-running |
| 4 | `stupa-ollama-pull` | `ollama/ollama` | Pulls the model into Ollama, then **exits 0** — **`--profile ollama` only** | one-shot |

**Steady state = 2 running containers** (`stupa-redis` + `stupa-backend`) with Bedrock.
With `LLM_PROVIDER=local` and `--profile ollama`: 3, plus `stupa-ollama-pull` once at startup.

### Why not more containers?

- **ChromaDB is embedded**, not a server. `langchain-chroma` opens the DB in-process inside
  `backend` and persists files to the `app-data` volume. No separate DB container needed.
- **The crawler is bundled into `backend`**, not its own service. `app/api/crawl.py` launches
  it with `subprocess.Popen(["node", "crawler/crawler.js", ...])`, so Node.js + the Playwright
  Chromium browser must live in the same container as the API. `POST /crawl` works out of the box.

---

## 2. Prerequisites

- Docker Engine 24+ and Docker Compose v2 (`docker compose`, not `docker-compose`).
- **Disk:** ~7 GB (backend image ~2.5 GB incl. baked embedding model, Ollama image ~1.5 GB,
  model weights ~3.3 GB).
- **RAM:** ~8 GB recommended (Ollama qwen3.5:2b ~2 GB + backend/embeddings ~1.5 GB).
- (Optional) NVIDIA GPU + [nvidia-container-toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
  for fast inference. **CPU-only works without any of this.**

### Build optimizations already applied

- **CPU-only PyTorch** — skips the multi-GB CUDA wheel (embeddings run on CPU).
- **Embedding model pre-baked** into the image — first `/query` is instant and the container
  needs no internet at runtime to embed.
- **Non-root user** (`appuser`) — security best practice *and* what lets the Playwright
  Chromium crawler run without a `--no-sandbox` code change.
- **Healthcheck** built into the image (`/health`).

---

## 3. Deploy (one command, nothing manual)

```bash
docker compose up -d --build
```

That's it. This single command:

1. Builds the backend image (Python deps, Node + Playwright Chromium, **embedding model baked in**).
2. Starts Ollama and **auto-pulls the model** (`ollama-pull`, runs once).
3. Starts the backend only **after** the model is ready (`depends_on` ordering).
4. Creates all data volumes and directories automatically.

No model downloads, no `ollama pull`, no DB setup, no folder creation by hand.

Watch it come up (first model pull takes a few minutes):

```bash
docker compose logs -f
```

### Vector DBs are built automatically on first run

The Chroma databases are **not** in git (they're generated data). The container builds them
itself on first boot, via `docker/entrypoint.sh` — no manual crawl/upload needed:

1. **Uploads corpus** — ingests every file in `data/uploads/` (the bundled `.docx` docs) into
   `data/chroma`.
2. **Website corpus** — crawls `SEED_CRAWL_DOMAIN` (default `stupasports.ai`) in the background
   once the API is up, populating `data/chroma_website`.

Both are guarded by marker files (`.seeded_docs`, `.seeded_web`) in the `app-data` volume, so
**restarts never re-ingest or re-crawl**. Controls (in `docker-compose.yml`):

- `SEED_ON_START=0` — disable all auto-seeding.
- `SEED_CRAWL_DOMAIN=""` — keep doc ingestion but skip the website crawl.
- `SEED_CRAWL_DOMAIN=example.com` — crawl a different site.

To force a fresh rebuild of the DBs: `docker compose down -v` (wipes the volume) then
`docker compose up -d` re-seeds from scratch.

### `.env` is optional

The stack boots **with no `.env` file**. You only need one to turn on **Jira ticketing**
Without it, the chatbot, RAG, demo
booking, and crawler all work; the ticket wizard just replies "not configured". To enable
Jira: `cp .env.example .env`, fill in the values, then `docker compose up -d`.

Verify:

```bash
curl http://localhost:8000/health
# {"status":"healthy","app_name":"RAG Backend","version":"1.0"}
```

Interactive API docs: <http://localhost:8000/docs>

---

## 4. Which model answers: Bedrock (default) or local Ollama

Production answers with **Ministral 3 8B on Amazon Bedrock** (`mistral.ministral-3-8b-instruct`,
region `ap-south-1`, set in `app/config/config.production.yaml` → `llm.bedrock_*`). It needs
no Ollama container. Put these two lines in the server's `.env`:

```bash
LLM_PROVIDER=bedrock                 # bedrock | local
AWS_BEARER_TOKEN_BEDROCK=<Bedrock API key>
```

Then `docker compose up -d --build` starts only `redis` + `backend`.

Eval of 2026-12-15 (`scripts/eval_answers.py`, 50 questions): Bedrock 97.3–99.3%, median
1.5 s per answer; local qwen3.5:2b 95.0%, median 2.5 s. About 1,080 input + 55 output tokens
per question (~$6 a month for 30,000 questions at $0.18 per 1M tokens in Mumbai).

If the answers fail, the backend log names the cause: a wrong or expired key, the region, or no
model access for the AWS account.

**Back to the local model:** set `LLM_PROVIDER=local` in `.env`, then
`docker compose --profile ollama up -d --build`. That also starts the two Ollama containers
described below.

## 5. How the Ollama LLM is deployed (LLM_PROVIDER=local only)

1. The `ollama` service uses the official `ollama/ollama` image, which runs `ollama serve`.
   Pulled models persist in the **`ollama-models`** volume (`/root/.ollama`) — pulled once,
   reused across restarts.
2. The `ollama-pull` one-shot container waits until Ollama is healthy, then runs
   `ollama pull qwen3.5:2b-q4_K_M` against it and exits.
3. The `backend` connects to it at **`http://ollama:11434`** (the compose service name),
   configured in `app/config/config.production.yaml` → `llm.local_base_url`.

### Changing the model

Two places must agree:

```bash
# .env  (drives the ollama-pull container)
OLLAMA_MODEL=llama3.1:8b-instruct-q4_K_M   # e.g. a larger model
```
```yaml
# app/config/config.production.yaml  (drives the backend)
llm:
  local_model_name: "llama3.1:8b-instruct-q4_K_M"
```
Then `docker compose --profile ollama up -d --build backend ollama-pull`.

### Enabling GPU

Uncomment the `gpus: all` (or the `deploy.resources` block) under the `ollama` service in
`docker-compose.yml`, then `docker compose up -d ollama`.

---

## 5. Data & persistence (volumes)

| Volume | Mount | Contents |
|--------|-------|----------|
| `app-data` | `/app/data` | Chroma stores (`chroma`, `chroma_website`), uploads, ticket/demo session JSON, attachments |
| `hf-cache` | `/app/.cache/huggingface` | Embedding model `intfloat/multilingual-e5-base`, cached so it isn't re-downloaded |
| `ollama-models` | `/root/.ollama` | Pulled LLM weights |
| `redis-data` | `/data` (redis) | Redis AOF: question-limit counters and the not yet synced usage events |

`docker compose down` keeps volumes. `docker compose down -v` **deletes all data** (vector
index, sessions, models).

---

## 6. Common operations

```bash
# Crawl a site into the website corpus (runs inside the backend container)
curl -X POST http://localhost:8000/crawl \
  -H "Content-Type: application/json" \
  -d '{"domain":"stupasports.ai","max_pages":100}'

# Upload a document to the uploads corpus
curl -X POST http://localhost:8000/upload -F "file=@./mydoc.pdf"

# Ask a question
curl -X POST http://localhost:8000/stupa-chat \
  -H "Content-Type: application/json" \
  -d '{"question":"What does Stupa offer?"}'

# Rebuild after code changes
docker compose up -d --build backend

# Tail logs / shell in
docker compose logs -f backend
docker compose exec backend bash
```

---

## 7. The one thing to know before a browser frontend connects (CORS)

`app/main.py` hardcodes the allowed CORS origins to `localhost:4200/3000`. This is the **only**
deployment concern not covered by config/env. It matters **only for browsers calling the API
from a different origin**. Two zero-code-change ways to handle it:

- **Recommended:** put a reverse proxy in front and serve the frontend and the API on the
  **same origin** (e.g. site at `https://app.example.com`, API proxied under
  `https://app.example.com/api/...` — the app already mirrors every route under `/api`).
  Same origin → no CORS preflight → nothing to change.
- Server-to-server callers, curl, mobile apps, and SSE clients are unaffected by CORS.

(If you must allow a *different* browser origin directly, that single list in `main.py` is the
one line you'd touch.)

## 8. Production notes

- **Single worker per backend container.** Chat history (`chat_memory.py`) and the LLM/vector
  singletons are in-process. To scale horizontally, either run replicas behind a load balancer
  with **sticky sessions** (the `X-Session-Id` cookie/header), or first move `chat_memory.py`
  to Redis (its docstring already anticipates this) and make the Chroma volume shared/external.
- **Logs** are JSON in production (`logging.json_format: true` in `config.production.yaml`) —
  friendly for log shippers.
- **Secrets** come only from `.env` at runtime; `.dockerignore` keeps `.env` out of the image.
- The crawler runs **inside** the backend container (Node + Playwright Chromium are baked in,
  non-root); `POST /crawl` works with no extra setup.
- **Question limits** (`chat_limits` in `config.production.yaml`, `mode` off / observe / enforce;
  changing it needs a rebuild, as the YAML is in the image). Counters live in Redis and are synced
  to MongoDB (the chat store's database) every `drain_seconds`; with Redis down the limits are
  checked in MongoDB, and with both down questions get a 503.
  - Production uses the gateway's Redis, not the `redis` container: set
    `REDIS_URL=redis://:PASSWORD@HOST:6379/1` in `.env` (`rediss://` for TLS).
  - That Redis must be **6.2 or newer** (`XAUTOCLAIM`, `SET EXAT`), with **AOF on**
    (`appendonly yes`, `appendfsync everysec`) and `maxmemory-policy` **`noeviction`** or
    `volatile-lru`; an `allkeys-*` policy can evict the usage stream before it is synced.
  - The MongoDB user needs `createIndex`: the app creates `chat_usage`, `chat_quota`,
    `chat_fallback_requests` and `chat_outage_users` indexes at startup.
  - Deploy this backend **before** the gateway: the gateway calls `/api/app-chat/quota/reserve`
    before every question, which an older backend answers with 404.
- Put a TLS-terminating reverse proxy (nginx/Caddy/Traefik) in front of `:8000` for public use.
