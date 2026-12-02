"""Redis Pub/Sub fan-out for this app instance.

One Pub/Sub connection per instance is shared by every room: joining a room on this
instance SUBSCRIBEs its channel on that connection, and the last local user leaving
UNSUBSCRIBEs it. A single listener task reads the connection and routes each message
into a per-room queue, which a lightweight per-room task drains to the local sockets.
That keeps per-room message order, and one slow client only delays its own room.

This replaced a dedicated Redis connection per active room. redis-py caps a client's
pool at 100 connections and fails fast, so past ~100 active rooms per instance new
room subscribers died on SUBSCRIBE and those rooms silently stopped receiving messages.
"""
import asyncio
from uuid import UUID

from loguru import logger
import app.core.redis as redis_module

ROOM_CHANNEL_PREFIX = "room:"
# Always-subscribed channel so the listener never sees "no subscriptions" and exits.
_KEEPALIVE_CHANNEL = "pulseroom:instance"

_pubsub = None
_listener: asyncio.Task | None = None
_manager = None
_rooms: dict[UUID, tuple[asyncio.Queue, asyncio.Task]] = {}


async def start_subscriber(manager) -> None:
    """Open this instance's shared Pub/Sub connection. Called from the app lifespan."""
    global _pubsub, _listener, _manager
    if redis_module.redis_client is None:
        logger.error("Cannot start Pub/Sub subscriber: Redis is unavailable")
        return
    _manager = manager
    _rooms.clear()
    _pubsub = redis_module.redis_client.pubsub()
    await _pubsub.subscribe(_KEEPALIVE_CHANNEL)
    _listener = asyncio.create_task(_listen())


async def stop_subscriber() -> None:
    global _pubsub, _listener
    for _, task in _rooms.values():
        task.cancel()
    _rooms.clear()
    if _listener is not None:
        _listener.cancel()
        await asyncio.gather(_listener, return_exceptions=True)
        _listener = None
    if _pubsub is not None:
        try:
            await _pubsub.aclose()
        except Exception as e:
            logger.warning(f"Error closing Pub/Sub connection: {e}")
        _pubsub = None


async def _listen() -> None:
    while True:
        try:
            async for message in _pubsub.listen():
                if message["type"] != "message":
                    continue
                channel = message["channel"]
                if not channel.startswith(ROOM_CHANNEL_PREFIX):
                    continue
                try:
                    room_id = UUID(channel[len(ROOM_CHANNEL_PREFIX):])
                except ValueError:
                    continue
                entry = _rooms.get(room_id)
                if entry is not None:
                    entry[0].put_nowait(message["data"])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # redis-py reconnects and resubscribes on the next read; back off and retry.
            logger.exception(f"Pub/Sub listener error, retrying: {e}")
            await asyncio.sleep(1)


async def _broadcast_room(room_id: UUID, queue: asyncio.Queue) -> None:
    while True:
        data = await queue.get()
        try:
            await _manager.broadcast(room_id, data)
        except Exception as e:
            logger.exception(f"Broadcast to room {room_id} failed: {e}")


async def ensure_room_subscriber(room_id: UUID) -> bool:
    """Make sure this instance receives room_id's messages. Returns False if it can't."""
    if room_id in _rooms:
        return True
    if _pubsub is None:
        logger.error(f"Cannot subscribe to room {room_id}: Pub/Sub subscriber not running")
        return False
    queue: asyncio.Queue = asyncio.Queue()
    _rooms[room_id] = (queue, asyncio.create_task(_broadcast_room(room_id, queue)))
    try:
        await _pubsub.subscribe(f"{ROOM_CHANNEL_PREFIX}{room_id}")
    except Exception as e:
        logger.error(f"Failed to subscribe to room {room_id}: {e}")
        _, task = _rooms.pop(room_id)
        task.cancel()
        return False
    return True


async def stop_room_subscriber(room_id: UUID) -> None:
    entry = _rooms.pop(room_id, None)
    if entry is None:
        return
    entry[1].cancel()
    if _pubsub is not None:
        try:
            await _pubsub.unsubscribe(f"{ROOM_CHANNEL_PREFIX}{room_id}")
        except Exception as e:
            logger.error(f"Failed to unsubscribe from room {room_id}: {e}")
