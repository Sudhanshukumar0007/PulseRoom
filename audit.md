# PulseRoom Audit

Audit date: 2026-07-20

Scope reviewed: FastAPI app, auth, room APIs, WebSocket chat flow, Redis pub/sub and presence code, Alembic migrations, Docker configuration, and tests.

Test execution note: I did not complete a local test run from this Windows shell. `uv run pytest` was blocked by local environment/cache/venv issues, and you noted the project is intended to run under WSL2.

## Critical

### 1. Stored XSS in the built-in chat client can expose user access tokens

**Files:** `app/main.py:114`, `app/main.py:128`, `app/main.py:162`, `app/main.py:166`, `app/main.py:195`

The root debug client prompts for an access token and keeps it in JavaScript state, then renders chat messages by constructing HTML from `data.sender` and `data.content` and assigning it via `li.innerHTML`. A malicious room member can send HTML/JavaScript as a chat message. When another user opens the built-in client and receives that message, the script can execute in their browser and read the token variable or interact with the active WebSocket.

Impact: account/session compromise for users of the built-in web client, plus persistent compromise because messages are saved and replayed as history.

Recommendation: never render user-controlled message content with `innerHTML`. Use `textContent`/text nodes for sender and content, or sanitize with a proven HTML sanitizer if rich text is required. Also avoid keeping bearer tokens in URL/query strings or page-global JavaScript state.

## High

### 1. `/auth/me` is expected by tests but is not implemented

**Files:** `tests/test_auth.py:60`, `tests/test_auth.py:71`, `app/api/v1/auth.py:11`

The test suite expects `GET /auth/me` to reject missing/invalid tokens and return the current user for a valid token. The auth router only defines `/auth/register` and `/auth/login`.

Impact: the auth API contract is incomplete and `test_me_requires_valid_token` will fail. Clients also have no supported endpoint to validate or fetch the current authenticated user.

Recommendation: add `GET /auth/me` with `response_model=UserResponse` and `user: User = Depends(get_current_user)`.

### 2. `create_app()` returns an app without the WebSocket and root routes

**Files:** `app/main.py:42`, `app/main.py:76`, `app/main.py:80`, `app/main.py:246`, `app/main.py:250`

`app = create_app()` is executed before the root and WebSocket routes are registered. Those routes are attached to the module-level `app`, not to every app produced by `create_app()`.

Impact: any tests, workers, or future code that import and call `create_app()` receive an app with `/health`, `/auth/*`, and `/rooms/*`, but no `/` or `/ws/{room_id}`. This causes inconsistent behavior between the factory and the deployed module variable.

Recommendation: move all route registration into `create_app()` or move WebSocket/root routes into routers that are included inside the factory.

### 3. WebSocket chat silently breaks when Redis is unavailable

**Files:** `app/main.py:35`, `app/main.py:273`, `app/pubsub/subscriber.py:8`, `app/pubsub/subscriber.py:9`, `app/pubsub/publisher.py:6`

Startup allows Redis connection failure and continues running, but a WebSocket connection still calls `ensure_room_subscriber()`. The subscriber task then dereferences `redis_module.redis_client.pubsub()` without checking for `None`. Publishing also only logs and drops messages when Redis is missing.

Impact: users can connect and send messages, but messages are not delivered. The failure is easy to miss because the endpoint accepts the WebSocket and the task failure happens in the background.

Recommendation: either make Redis a required startup dependency for chat, reject WebSocket chat while Redis is unavailable, or implement a local in-process fallback for single-instance operation.

### 4. A failed send can kill the room subscriber task

**Files:** `app/pubsub/subscriber.py:11`, `app/pubsub/subscriber.py:15`, `app/main.py:239`

The Redis listener only catches `asyncio.CancelledError`. If `manager.broadcast()` raises while sending to one stale or broken WebSocket, the `_listen()` task exits and no replacement is started until another connection calls `ensure_room_subscriber()`.

Impact: one bad connection can stop message fan-out for the whole room on that app instance.

Recommendation: make broadcast resilient per connection: catch send failures, remove dead sockets, continue sending to others, and log unexpected subscriber exceptions before restarting or marking the room subscriber unhealthy.

### 5. Docker starts the app without applying migrations

**Files:** `Dockerfile:15`, `docker-compose.yml:36`, `docker-compose.yml:53`

The app containers start `uvicorn` directly. There is no migration step such as `alembic upgrade head` before serving traffic.

Impact: a fresh `docker compose up` can start healthy app containers against an empty Postgres database, causing runtime failures on the first auth/room/message requests.

Recommendation: add a migration job/service or an entrypoint that runs migrations before starting the app. Prefer a one-shot migration service if multiple app replicas are started.

## Medium

### 1. Access tokens are passed in WebSocket query strings

**Files:** `app/main.py:128`, `app/websockets/auth.py:8`

The WebSocket auth token is read from `?token=...`. Query strings are commonly captured in browser history, reverse-proxy logs, server access logs, monitoring tools, and screenshots.

Impact: bearer token leakage becomes more likely.

Recommendation: prefer a secure cookie, a short-lived one-time WebSocket ticket, or a subprotocol/header-based auth flow where supported by the client environment.

### 2. WebSocket chat payloads are not validated before database writes

**Files:** `app/main.py:320`, `app/main.py:330`, `app/services/message_service.py:6`, `app/models/message.py:25`

For `type == "chat"`, the code passes `msg.get("content")` directly into `save_message()`. Missing, null, non-string, empty, or oversized content is not rejected before the ORM write.

Impact: invalid payloads can raise database errors, close the WebSocket unexpectedly, and leave the session in a failed transaction state.

Recommendation: validate WebSocket messages with a Pydantic schema or explicit checks before saving. Enforce string type, trim policy, non-empty content, and max length at the WebSocket boundary.

### 3. `last_seen_message_id` can reference a message from another room

**Files:** `app/main.py:278`, `app/services/message_service.py:30`, `app/services/message_service.py:36`

`get_messages_since()` fetches the reference message by ID only, then uses its `sent_at` to query messages in the current room. It does not require the reference message to belong to the same room.

Impact: a client can pass an unrelated message ID and receive an incorrect slice of history for the current room.

Recommendation: query the reference message with both `id == since_message_id` and `room_id == room_id`; otherwise fall back or return a validation error.

### 4. Redis health reports degraded when Redis is intentionally optional

**Files:** `app/main.py:35`, `app/main.py:66`, `app/core/redis.py:7`

Startup treats Redis as optional and continues if unavailable, but `/health` calls `get_redis()` and marks the service degraded when the client is not initialized.

Impact: operational semantics are unclear. Either Redis is required for a healthy app, or Redis-backed features should be disabled with a clear health detail.

Recommendation: decide whether Redis is mandatory. If mandatory, fail startup. If optional, expose feature-level health instead of marking the whole service degraded.

## Low

### 1. `get_redis` is imported but unused in typing presence

**Files:** `app/presence/typing.py:3`

This is dead code and makes the module look like it may have two Redis access paths.

Recommendation: remove the unused import.

### 2. `logger` is missing in the typing presence exception path

**Files:** `app/presence/typing.py:13`

If Redis raises inside `set_typing_indicator()`, the exception handler references `logger` without importing it.

Impact: the real Redis error is replaced by `NameError`, making diagnosis harder. In the current WebSocket path, that can also bubble out of the typing branch.

Recommendation: import `logger` from `loguru` or avoid catching the exception here and let a higher-level handler log it.

### 3. Project targets Python 3.14 only

**Files:** `pyproject.toml:6`, `Dockerfile:1`

The project requires `>=3.14` and uses `python:3.14-slim`. This may be intentional, but it narrows deployment options and can expose the project to ecosystem instability because some packages may lag behind the newest Python release.

Recommendation: if 3.14 is not required, target a stable supported runtime such as 3.12 or 3.13 and regenerate the lockfile.

### 4. `DEBUG` defaults to enabled

**Files:** `app/core/config.py:5`, `app/main.py:46`

`DEBUG` defaults to `True`, and that value is passed into FastAPI.

Impact: production deployments that forget to set `DEBUG=false` run with debug behavior enabled.

Recommendation: default `DEBUG` to `False` and enable it explicitly in local development.

## Suggested Fix Order

1. Fix the stored XSS in the debug chat client.
2. Add `/auth/me` or remove/update the failing test contract.
3. Move all route registration into `create_app()`.
4. Decide Redis dependency semantics and make WebSocket behavior explicit when Redis is down.
5. Add migration execution to Docker startup/deployment.
6. Validate all WebSocket payloads before writing to the database.
