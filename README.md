# PulseRoom

PulseRoom is a FastAPI backend for room-based realtime chat. It supports authenticated users, rooms, room membership, WebSocket chat, Redis-backed fan-out across multiple app instances, ephemeral presence and typing indicators, persisted message history, reconnect history replay, and per-user message rate limiting.

The project ships with a minimal, dark-themed frontend served at `/app` — login, room management, and live WebSocket chat — built in vanilla HTML/CSS/JS with no build step or external framework.

## Demo

**Live:** [https://pulseroom-6r1l.onrender.com](https://pulseroom-6r1l.onrender.com)

| URL | Purpose |
|---|---|
| [`/app`](https://pulseroom-6r1l.onrender.com/app) | Frontend — login / register |
| [`/app/chat.html`](https://pulseroom-6r1l.onrender.com/app/chat.html) | Frontend — chat rooms |
| [`/docs`](https://pulseroom-6r1l.onrender.com/docs) | Interactive API docs (Swagger) |
| [`/health`](https://pulseroom-6r1l.onrender.com/health) | DB + Redis health check |

For local development:

| URL | Purpose |
|---|---|
| `http://localhost:8000/app` | Frontend — login / register |
| `http://localhost:8000/app/chat.html` | Frontend — chat rooms |
| `http://localhost:8000/docs` | API docs |

To use the frontend:

1. Open [`/app`](https://pulseroom-6r1l.onrender.com/app) and create an account.
2. Create a room — you are automatically joined as a member.
3. Share the room ID with another user so they can join.
4. Open the chat and start messaging in real time.

To test the API directly, use the [`/docs`](https://pulseroom-6r1l.onrender.com/docs) page.

## What It Does

- Registers and authenticates users with JWT access tokens.
- Creates chat rooms and automatically joins the room creator.
- Lets authenticated users join rooms and list their rooms/members.
- Accepts WebSocket connections only from authenticated room members.
- Persists chat messages in PostgreSQL.
- Replays recent messages when a user connects.
- Supports reconnect catch-up with `last_seen_message_id`.
- Broadcasts live room events through Redis Pub/Sub so multiple app instances can serve the same room.
- Tracks presence and typing state in Redis using TTL keys.
- Applies a Redis-backed sliding-window message rate limit.
- Provides `/health` for database and Redis health checks.

## Architecture

```text
Client
  |
  | HTTP: register, login, rooms
  | WS: /ws/{room_id}?token=...
  v
FastAPI app instance
  |
  | SQLAlchemy async
  v
PostgreSQL
  - users
  - rooms
  - room_members
  - messages

FastAPI app instance
  |
  | Redis async client
  v
Redis
  - Pub/Sub channels: room:{room_id}
  - Presence keys: presence:{room_id}:{user_id}
  - Typing keys: typing:{room_id}:{user_id}
  - Rate-limit sorted sets
```

For horizontal scaling, each app instance keeps only its own local WebSocket connections in memory. When a message or room event is produced, the app publishes it to Redis. Every active instance subscribed to that room receives the event and forwards it to its local WebSocket clients.

Each instance uses **one** Redis Pub/Sub connection for all rooms: it subscribes to a room's channel when the first local user joins and unsubscribes when the last one leaves. A single listener routes messages into per-room queues, so message order is kept per room and one slow client only delays its own room. WebSocket handlers do not hold a database connection while idle; each DB operation (auth, history, saving a message) opens a short session from the pool.

## Performance

Measured with [`scripts/loadtest.py`](scripts/loadtest.py) against the two-instance Docker Compose stack (2 app instances, PostgreSQL 16, Redis 7). Every message goes through the real path: WebSocket → rate limit → PostgreSQL insert → Redis Pub/Sub → fan-out to every room member on both instances.

| Metric | Result |
|---|---|
| Concurrent authenticated WebSockets | **10,000** across 2 instances, 100% connected, 100% fan-out delivery (highest level tested) |
| End-to-end message latency, 100 msgs/s in / 1,000 deliveries/s out | **p50 12 ms, p95 21–24 ms**, 100% delivered and persisted |
| End-to-end message latency, 250 msgs/s in / 2,500 deliveries/s out | **p50 20 ms**, p95 390 ms, 100% delivered and persisted |
| Cross-instance vs same-instance latency | Same within ~1 ms at p50 (Redis hop is not the bottleneck) |
| Reconnect replay (`last_seen_message_id`), reconnecting to the *other* instance | **100/100** trials, **2,700/2,700** missed messages recovered, **0** duplicates, catch-up p50 52 ms / p95 85 ms |
| Sustained connection ramp | ~150–230 new authenticated connections/s |

**Before / after the connection-handling fixes**

| | Before | After |
|---|---|---|
| Max concurrent WebSockets (2 instances) | **30**: each socket held a pooled DB connection for its whole life, so SQLAlchemy's default pool (5 + 10 overflow) capped each instance at 15 and the 31st connection timed out | **10,000+** (not the limit, just the highest level tested) |
| Rooms with working fan-out per instance | **~100**: one dedicated Redis connection per room hit redis-py's 100-connection cap, and later rooms silently received nothing | Unbounded by connections: one shared Pub/Sub connection per instance |

**Where it saturates.** At 500 msgs/s in (~5,000 deliveries/s out) both app processes reach ~100% CPU and latency climbs to seconds. Each instance is a single Uvicorn worker, so throughput scales by adding instances behind Redis Pub/Sub, not by tuning one process.

**Test environment.** Docker Desktop on Windows 11 (WSL2), 8 vCPU and ~3.7 GiB RAM for Docker, shared by the app instances, Postgres, Redis and the load generator. Each app instance is one Uvicorn process. The load generator runs inside the Compose network so host port-forwarding doesn't add latency. Numbers on dedicated hardware will differ. Treat these as a reproducible baseline, not a production SLA.

**Reproduce:**

```bash
docker compose up -d --build
docker compose run --rm --no-deps -v ./scripts:/app/scripts app1     uv run python scripts/loadtest.py all --out /app/scripts/results.json
```

Scenarios can also be run individually: `connections` (`--levels 100,1000,10000`), `latency` (`--rooms`, `--latency-room-size`, `--interval`, `--duration`) and `replay` (`--trials`). Keep `--interval` at 2 s or more, or the per-user rate limit (10 messages per 10 s) will reject messages and skew the latency numbers.

## Tech Stack

- FastAPI
- SQLAlchemy async
- PostgreSQL with `asyncpg`
- Redis async client
- Alembic migrations
- JWT auth with `python-jose`
- `bcrypt` password hashing
- `uv` for dependency management
- Pytest and pytest-asyncio
- Docker and Docker Compose

## Project Layout

```text
app/
  api/v1/              HTTP routes for auth and rooms
  core/                config, security, Redis, rate limiting
  db/                  SQLAlchemy engine/session/base
  models/              SQLAlchemy models
  presence/            Redis presence and typing helpers
  pubsub/              Redis publish/subscribe helpers
  schemas/             Pydantic request/response schemas
  services/            business logic for users, rooms, messages
  websockets/          WebSocket auth helper
  main.py              FastAPI app, health route, WebSocket endpoint, static frontend mount

migrations/            Alembic migration environment and revisions
tests/                 HTTP and WebSocket integration tests
scripts/loadtest.py    load test: concurrency, latency/throughput, reconnect replay
docker-compose.yml     Local Postgres + Redis + two app instances
Dockerfile             App container image
```

## Requirements

- Python 3.14
- `uv`
- PostgreSQL
- Redis

For local development, Docker Compose is the easiest way to run PostgreSQL and Redis.

## Environment Variables

Create a local `.env` file:

```env
DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/pulseroom
REDIS_URL=redis://localhost:6379/0
SECRET_KEY=replace-this-with-a-long-random-secret
ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=15
REFRESH_TOKEN_EXPIRE_TIME=7
DEBUG=false
```

Optional tuning (defaults shown). These are per app instance: keep `instances × (DB_POOL_SIZE + DB_MAX_OVERFLOW)` below PostgreSQL's `max_connections`.

```env
DB_POOL_SIZE=10
DB_MAX_OVERFLOW=10
REDIS_MAX_CONNECTIONS=100
```

Do not commit `.env`. It is ignored by git and excluded from Docker builds.

## Local Setup

Install dependencies:

```bash
uv sync --frozen
```

Start PostgreSQL and Redis:

```bash
docker compose up -d postgres redis
```

Apply migrations:

```bash
uv run alembic upgrade head
```

Run the app:

```bash
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Open the frontend:

```text
http://localhost:8000/app
```

## Docker Compose

Run the full local stack:

```bash
docker compose up --build
```

Compose starts:

- PostgreSQL on `localhost:5432`
- Redis on `localhost:6379`
- A migration container that runs `alembic upgrade head`
- App instance 1 on `localhost:8000`
- App instance 2 on `localhost:8001`

This setup is useful for testing Redis Pub/Sub fan-out across two app instances.

## API Overview

### Auth

Register:

```http
POST /auth/register
Content-Type: application/json

{
  "name": "Alice",
  "email": "alice@example.com",
  "password": "secret123"
}
```

Login:

```http
POST /auth/login
Content-Type: application/x-www-form-urlencoded

username=alice@example.com&password=secret123
```

Current user:

```http
GET /auth/me
Authorization: Bearer <access_token>
```

### Rooms

Create a room:

```http
POST /rooms/
Authorization: Bearer <access_token>
Content-Type: application/json

{
  "name": "General"
}
```

Join a room:

```http
POST /rooms/{room_id}/join
Authorization: Bearer <access_token>
```

List my rooms:

```http
GET /rooms/me
Authorization: Bearer <access_token>
```

List room members:

```http
GET /rooms/{room_id}/members
Authorization: Bearer <access_token>
```

### Health

```http
GET /health
```

The health response reports database and Redis status.

## WebSocket Protocol

Connect:

```text
ws://localhost:8000/ws/{room_id}?token=<access_token>
```

Reconnect with missed-message replay:

```text
ws://localhost:8000/ws/{room_id}?token=<access_token>&last_seen_message_id=<message_id>
```

The user must be authenticated and must already be a member of the room. Redis must be available because live chat fan-out depends on Redis Pub/Sub.

### Client Messages

Ping/presence refresh:

```json
{ "type": "ping" }
```

Typing indicator:

```json
{ "type": "typing" }
```

Chat message:

```json
{ "type": "chat", "content": "hello" }
```

Chat content must be a non-empty string and cannot exceed 1024 characters.

### Server Messages

Greeting:

```text
Connected as Alice
```

Chat:

```json
{
  "type": "chat",
  "id": "message-uuid",
  "sender": "Alice",
  "content": "hello"
}
```

Typing:

```json
{
  "type": "typing",
  "user": "Alice"
}
```

System event:

```json
{
  "type": "system",
  "content": "Alice joined the chat"
}
```

## Testing

The tests expect PostgreSQL and Redis to be running and migrated.

```bash
docker compose up -d postgres redis
uv run alembic upgrade head
uv run pytest
```

Expected result:

```text
15 passed
```

If `uv` warns about hardlinks under WSL or cross-filesystem paths, use:

```bash
export UV_LINK_MODE=copy
```

## CI

GitHub Actions is configured in:

```text
.github/workflows/ci.yml
```

CI starts PostgreSQL and Redis services, installs dependencies with `uv`, runs Alembic migrations, and runs the test suite.

## Deployment Notes

The Dockerfile starts the app with:

```bash
uv run alembic upgrade head && uv run uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}
```

For Render:

- Use the Docker runtime.
- Set environment variables in the Render dashboard.
- Set `DATABASE_URL` to Render PostgreSQL's internal connection string, converted to the async SQLAlchemy form if needed: `postgresql+asyncpg://...`.
- Set `REDIS_URL` to the Redis service URL.
- Set `SECRET_KEY` to a strong generated secret.
- Set `DEBUG=false`.
- The container now applies Alembic migrations before starting Uvicorn, so schema setup is not dependent on a separate dashboard step.and
- If your platform supports a pre-deploy command, keeping `uv run alembic upgrade head` there is still fine as an extra safety check.

If using Render auto-deploy, choose "After CI Checks Pass" once GitHub Actions is green.
