"""PulseRoom load test.

Measures, against live app instances (app1 + app2 from docker-compose.yml):

  connections  how many concurrent authenticated WebSockets the cluster holds,
               stepping through --levels, plus fan-out latency at each level
  latency      end-to-end chat latency (send -> every room member receives),
               split into same-instance vs cross-instance (Redis Pub/Sub) delivery,
               throughput, delivery ratio and persisted-message count
  replay       disconnect a user, have other members send messages, reconnect
               the user to the *other* instance with last_seen_message_id, and
               check every missed message comes back exactly once, in order
  all          all three

Users, rooms and memberships are inserted straight into Postgres and tokens are
minted with the app's own JWT helper, so seeding thousands of users does not
spend minutes in bcrypt. Everything else goes through the real WebSocket path.

Run it inside the compose network so host port-forwarding does not skew latency:

    docker compose up -d --build
    docker compose run --rm --no-deps -v ./scripts:/app/scripts app1 \
        uv run python scripts/loadtest.py all
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
import uuid
from pathlib import Path
from collections import Counter
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # make `app` importable

from sqlalchemy import func, insert, select
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from app.core.security import create_access_token
from app.db.session import AsyncSessionLocal
from app.models.message import Message
from app.models.room import Room
from app.models.room_member import RoomMember
from app.models.user import User

now = time.perf_counter


# --------------------------------------------------------------------------- helpers

def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    k = (len(s) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)


def summarize_ms(values: list[float]) -> dict:
    if not values:
        return {"count": 0}
    return {
        "count": len(values),
        "p50": round(pct(values, 50), 2),
        "p95": round(pct(values, 95), 2),
        "p99": round(pct(values, 99), 2),
        "max": round(max(values), 2),
    }


def raise_fd_limit() -> None:
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    except (ImportError, ValueError, OSError):
        pass


async def wait_for(predicate, timeout: float, step: float = 0.05) -> bool:
    deadline = now() + timeout
    while now() < deadline:
        if predicate():
            return True
        await asyncio.sleep(step)
    return predicate()


async def seed(n_rooms: int, room_size: int) -> list[tuple[uuid.UUID, list[dict]]]:
    """Insert n_rooms rooms with room_size members each; return [(room_id, [user...])]."""
    tag = uuid.uuid4().hex[:8]
    ts = datetime.now(timezone.utc)
    users, rooms, members, layout = [], [], [], []
    for r in range(n_rooms):
        room_id = uuid.uuid4()
        room_users = []
        for i in range(room_size):
            uid = uuid.uuid4()
            name = f"lt{tag}r{r}u{i}"
            users.append({"id": uid, "name": name, "email": f"{name}@load.test", "hashed_password": "!"})
            members.append({"id": uuid.uuid4(), "room_id": room_id, "user_id": uid, "joined_at": ts})
            room_users.append({"id": uid, "name": name, "token": create_access_token({"sub": str(uid)})})
        rooms.append({"id": room_id, "name": f"load-{tag}-{r}", "created_by": room_users[0]["id"], "created_at": ts})
        layout.append((room_id, room_users))

    async with AsyncSessionLocal() as db:
        await db.execute(insert(User), users)
        await db.execute(insert(Room), rooms)
        await db.execute(insert(RoomMember), members)
        await db.commit()
    return layout


class Client:
    def __init__(self, user: dict, room_id: uuid.UUID, base_url: str, instance: int, on_msg=None):
        self.user = user
        self.room_id = room_id
        self.base_url = base_url
        self.instance = instance
        self.on_msg = on_msg
        self.ws = None
        self.reader: asyncio.Task | None = None
        self.alive = False
        self.connect_ms: float | None = None
        self.error: str | None = None

    async def open(self, timeout: float, last_seen: str | None = None) -> None:
        url = f"{self.base_url}/ws/{self.room_id}?token={self.user['token']}"
        if last_seen:
            url += f"&last_seen_message_id={last_seen}"
        t0 = now()
        self.ws = await connect(url, open_timeout=timeout, ping_interval=None, close_timeout=2)
        greeting = await asyncio.wait_for(self.ws.recv(), timeout)
        if not str(greeting).startswith("Connected as"):
            raise RuntimeError(f"unexpected greeting: {greeting!r}")
        self.connect_ms = (now() - t0) * 1000
        self.alive = True
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        # Always drain the socket: an unread client would back-pressure the server's
        # room broadcast loop and distort everyone else's numbers.
        try:
            async for raw in self.ws:
                t = now()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if self.on_msg:
                    self.on_msg(self, msg, t)
        except ConnectionClosed:
            pass
        finally:
            self.alive = False

    async def send_chat(self, content: str) -> None:
        await self.ws.send(json.dumps({"type": "chat", "content": content}))

    async def close(self) -> None:
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
        if self.reader is not None:
            await asyncio.gather(self.reader, return_exceptions=True)
        self.alive = False


async def open_all(clients: list[Client], concurrency: int, timeout: float) -> float:
    sem = asyncio.Semaphore(concurrency)

    async def one(c: Client) -> None:
        async with sem:
            try:
                await asyncio.wait_for(c.open(timeout), timeout)
            except Exception as e:  # noqa: BLE001 - we want to count every failure mode
                c.error = type(e).__name__ + (f": {e}"[:100] if str(e) else "")
                if c.ws is not None:
                    try:
                        await c.ws.close()
                    except Exception:
                        pass

    t0 = now()
    await asyncio.gather(*(one(c) for c in clients))
    return now() - t0


async def close_all(clients: list[Client]) -> None:
    await asyncio.gather(*(c.close() for c in clients), return_exceptions=True)


# --------------------------------------------------------------------------- scenarios

async def scenario_connections(args, urls: list[str]) -> list[dict]:
    results = []
    for level in args.levels:
        n_rooms = max(1, level // args.room_size)
        layout = await seed(n_rooms, args.room_size)

        probe_sent: dict[str, float] = {}
        probe_lat: list[float] = []

        def on_msg(c, msg, t):
            if msg.get("type") == "chat":
                sent_at = probe_sent.get(msg.get("content", ""))
                if sent_at is not None:
                    probe_lat.append((t - sent_at) * 1000)

        clients = [
            Client(u, room_id, urls[i % len(urls)], i % len(urls), on_msg)
            for room_id, users in layout
            for i, u in enumerate(users)
        ]
        ramp_s = await open_all(clients, args.connect_concurrency, args.timeout)
        connected = sum(c.connect_ms is not None for c in clients)

        await asyncio.sleep(args.hold)
        alive_after_hold = sum(c.alive for c in clients)

        # Fan-out probe: one live member per room sends a message; every live member should get it.
        expected = 0
        senders = []
        for room_id, _ in layout:
            room_clients = [c for c in clients if c.room_id == room_id and c.alive]
            if room_clients:
                senders.append(room_clients[0])
                expected += len(room_clients)
        for c in senders:
            key = f"probe:{c.room_id}"
            probe_sent[key] = now()
            await c.send_chat(key)
        await wait_for(lambda: len(probe_lat) >= expected, 15)

        errors = Counter(c.error for c in clients if c.error)
        row = {
            "target": len(clients),
            "connected": connected,
            "alive_after_hold": alive_after_hold,
            "success_rate": round(connected / len(clients), 4),
            "ramp_seconds": round(ramp_s, 2),
            "connect_ms": summarize_ms([c.connect_ms for c in clients if c.connect_ms is not None]),
            "fanout_delivered": f"{len(probe_lat)}/{expected}",
            "fanout_ms": summarize_ms(probe_lat),
            "errors": dict(errors.most_common(3)),
        }
        results.append(row)
        print(json.dumps({"connections": row}), flush=True)

        await close_all(clients)
        if connected < len(clients) * 0.99 and not args.keep_going:
            print(f"stopping: only {connected}/{len(clients)} connected", flush=True)
            break
        await asyncio.sleep(args.cooldown)
    return results


async def scenario_latency(args, urls: list[str]) -> dict:
    layout = await seed(args.rooms, args.latency_room_size)
    sent: dict[str, tuple[float, int, int]] = {}  # content -> (t_send, instance, recipients)
    lat_same: list[float] = []
    lat_cross: list[float] = []
    rate_limited = 0

    def on_msg(c, msg, t):
        nonlocal rate_limited
        kind = msg.get("type")
        if kind == "chat":
            info = sent.get(msg.get("content", ""))
            if info is not None:
                ms = (t - info[0]) * 1000
                (lat_cross if info[1] != c.instance else lat_same).append(ms)
        elif kind == "system" and "too fast" in msg.get("content", ""):
            rate_limited += 1

    clients = [
        Client(u, room_id, urls[i % len(urls)], i % len(urls), on_msg)
        for room_id, users in layout
        for i, u in enumerate(users)
    ]
    await open_all(clients, args.connect_concurrency, args.timeout)
    connected = [c for c in clients if c.connect_ms is not None]
    room_live = Counter(c.room_id for c in connected)
    await asyncio.sleep(2)  # let the "X joined" broadcasts settle

    cpu0 = time.process_time()
    t_start = now()
    deadline = t_start + args.duration

    async def sender(c: Client) -> None:
        offset = random.uniform(0, args.interval)
        seq = 0
        while True:
            due = t_start + offset + seq * args.interval
            if due >= deadline or not c.alive:
                return
            await asyncio.sleep(max(0.0, due - now()))
            key = f"m:{c.user['name']}:{seq}"
            sent[key] = (now(), c.instance, room_live[c.room_id])
            try:
                await c.send_chat(key)
            except ConnectionClosed:
                sent.pop(key, None)
                return  # server dropped us (e.g. overloaded); counted via delivery_ratio
            seq += 1

    await asyncio.gather(*(sender(c) for c in connected))
    send_window = now() - t_start
    expected = sum(info[2] for info in sent.values())
    await wait_for(lambda: len(lat_same) + len(lat_cross) >= expected, 20)
    client_cpu = (time.process_time() - cpu0) / (now() - t_start)

    async with AsyncSessionLocal() as db:
        persisted = await db.scalar(
            select(func.count()).select_from(Message).where(
                Message.room_id.in_([room_id for room_id, _ in layout]),
                Message.content.like("m:%"),
            )
        )

    delivered = len(lat_same) + len(lat_cross)
    result = {
        "users": len(clients),
        "connected": len(connected),
        "rooms": args.rooms,
        "room_size": args.latency_room_size,
        "per_user_interval_s": args.interval,
        "duration_s": round(send_window, 1),
        "messages_sent": len(sent),
        "messages_persisted": persisted,
        "msgs_per_sec_in": round(len(sent) / send_window, 1),
        "deliveries_expected": expected,
        "deliveries_received": delivered,
        "delivery_ratio": round(delivered / expected, 5) if expected else None,
        "deliveries_per_sec_out": round(delivered / send_window, 1),
        "rate_limited_replies": rate_limited,
        "latency_all_ms": summarize_ms(lat_same + lat_cross),
        "latency_same_instance_ms": summarize_ms(lat_same),
        "latency_cross_instance_ms": summarize_ms(lat_cross),
        "client_cpu_utilisation": round(client_cpu, 2),
    }
    print(json.dumps({"latency": result}), flush=True)
    await close_all(clients)
    return result


async def scenario_replay(args, urls: list[str]) -> dict:
    layout = await seed(args.trials, 1 + args.senders)
    outcomes: list[dict] = []

    async def trial(room_id, users) -> dict:
        a_user, sender_users = users[0], users[1:]
        live_a: list[dict] = []
        replay_a: list[tuple[float, dict]] = []
        echoes: dict[str, list[dict]] = {u["name"]: [] for u in sender_users}

        def on_a(c, msg, t):
            if msg.get("type") == "chat":
                live_a.append(msg)

        def on_sender(c, msg, t):
            if msg.get("type") == "chat" and msg.get("sender") == c.user["name"]:
                echoes[c.user["name"]].append(msg)

        def on_a2(c, msg, t):
            if msg.get("type") == "chat":
                replay_a.append((t, msg))

        a = Client(a_user, room_id, urls[0], 0, on_a)
        senders = [Client(u, room_id, urls[-1], len(urls) - 1, on_sender) for u in sender_users]
        clients = [a, *senders]
        try:
            await a.open(args.timeout)
            for s in senders:
                await s.open(args.timeout)

            await senders[0].send_chat("anchor")
            if not await wait_for(lambda: any(m["content"] == "anchor" for m in live_a), 5):
                return {"ok": False, "reason": "anchor not delivered"}
            last_seen = next(m["id"] for m in live_a if m["content"] == "anchor")
            await a.close()

            expected_by_sender = {}
            for s in senders:
                expected_by_sender[s.user["name"]] = [f"gap:{s.user['name']}:{k}" for k in range(args.gap)]
            await asyncio.gather(*(
                _send_seq(s, expected_by_sender[s.user["name"]]) for s in senders
            ))
            need = {s.user["name"]: args.gap + (1 if s is senders[0] else 0) for s in senders}
            if not await wait_for(lambda: all(len(echoes[n]) >= k for n, k in need.items()), 10):
                return {"ok": False, "reason": "senders' messages not confirmed"}

            # reconnect to the OTHER instance with the last id A saw
            a2 = Client(a_user, room_id, urls[-1], len(urls) - 1, on_a2)
            clients.append(a2)
            t0 = now()
            await a2.open(args.timeout, last_seen=last_seen)
            total = args.gap * len(senders)
            await wait_for(lambda: len(replay_a) >= total, 5)
            await asyncio.sleep(0.3)  # catch duplicates arriving late

            contents = [m["content"] for _, m in replay_a]
            expected_all = {c for seq in expected_by_sender.values() for c in seq}
            ordered = all(
                [c for c in contents if c in set(seq)] == seq for seq in expected_by_sender.values()
            )
            ok = len(contents) == total and set(contents) == expected_all and ordered
            catch_up_ms = (replay_a[-1][0] - t0) * 1000 if replay_a else None
            return {
                "ok": ok,
                "missed": total,
                "recovered": len(set(contents) & expected_all),
                "duplicates": len(contents) - len(set(contents)),
                "ordered": ordered,
                "catch_up_ms": catch_up_ms,
            }
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "reason": f"{type(e).__name__}: {e}"}
        finally:
            await close_all(clients)

    for i in range(0, len(layout), args.batch):
        outcomes += await asyncio.gather(*(trial(r, u) for r, u in layout[i:i + args.batch]))

    passed = [o for o in outcomes if o["ok"]]
    result = {
        "trials": len(outcomes),
        "passed": len(passed),
        "missed_messages_total": sum(o.get("missed", 0) for o in outcomes),
        "recovered_total": sum(o.get("recovered", 0) for o in outcomes),
        "duplicates_total": sum(o.get("duplicates", 0) for o in outcomes),
        "catch_up_ms": summarize_ms([o["catch_up_ms"] for o in outcomes if o.get("catch_up_ms") is not None]),
        "failures": Counter(o.get("reason", "content mismatch") for o in outcomes if not o["ok"]).most_common(3),
    }
    print(json.dumps({"replay": result}), flush=True)
    return result


async def _send_seq(client: Client, contents: list[str]) -> None:
    for c in contents:
        await client.send_chat(c)


# --------------------------------------------------------------------------- main

async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("scenario", choices=["connections", "latency", "replay", "all"])
    p.add_argument("--urls", default="ws://app1:8000,ws://app2:8000",
                   help="comma-separated instance base URLs; users are spread round-robin")
    p.add_argument("--timeout", type=float, default=10.0, help="per-connection open timeout (s)")
    p.add_argument("--connect-concurrency", type=int, default=100, help="max handshakes in flight")
    p.add_argument("--out", help="write the combined JSON results here")
    # connections
    p.add_argument("--levels", default="100,500,1000,2000,4000")
    p.add_argument("--room-size", type=int, default=20)
    p.add_argument("--hold", type=float, default=5.0)
    p.add_argument("--cooldown", type=float, default=3.0)
    p.add_argument("--keep-going", action="store_true", help="don't stop at the first level below 99%%")
    # latency
    p.add_argument("--rooms", type=int, default=50)
    p.add_argument("--latency-room-size", type=int, default=10)
    p.add_argument("--duration", type=float, default=30.0)
    p.add_argument("--interval", type=float, default=2.0,
                   help="seconds between messages per user (rate limit is 10 per 10s)")
    # replay
    p.add_argument("--trials", type=int, default=50)
    p.add_argument("--senders", type=int, default=3)
    p.add_argument("--gap", type=int, default=9, help="messages each sender sends while the user is away")
    p.add_argument("--batch", type=int, default=10)
    args = p.parse_args()
    args.levels = [int(x) for x in args.levels.split(",")]
    urls = args.urls.split(",")
    raise_fd_limit()

    out: dict = {"urls": urls}
    if args.scenario in ("connections", "all"):
        out["connections"] = await scenario_connections(args, urls)
    if args.scenario in ("latency", "all"):
        out["latency"] = await scenario_latency(args, urls)
    if args.scenario in ("replay", "all"):
        out["replay"] = await scenario_replay(args, urls)

    if args.out:
        with open(args.out, "w") as f:
            json.dump(out, f, indent=2)


if __name__ == "__main__":
    asyncio.run(main())
