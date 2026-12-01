"""Redis-backed run broker, shared by every langraph-server replica.

Each run's live events go to a Redis Stream (``aegra:run:{run_id}:events``), so a client
streaming or joining a run gets its events whichever replica executes it, and a consumer that
attaches late still reads the stream from the start (streaming_service drops what it already
replayed from Postgres). A ``finished`` key marks a run whose stream will get no more events.
Cancels go over pub/sub: the replica that holds the run's asyncio task cancels it.

Keys expire ``event_ttl_seconds`` after the last write; Postgres stays the source of truth for
replay after that.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from aegra_api.core.serializers import GeneralSerializer
from aegra_api.services.base_broker import BaseBrokerManager, BaseRunBroker, CancelHandler, is_end_event

logger = structlog.getLogger(__name__)

KEY_PREFIX = "aegra:run:"
CANCEL_CHANNEL = "aegra:run-cancel"
# Cap per-run stream length; a run emitting more than this drops its oldest live events
# (they are still in Postgres for replay).
STREAM_MAXLEN = 10_000
READ_BLOCK_MS = 1_000
READ_COUNT = 200

_serializer = GeneralSerializer()
_TUPLE_TAG = "__aegra_tuple__"


def _encode(obj: Any) -> Any:
    """JSON-ready form of a raw event; tuples are tagged so the SSE converter still sees tuples."""
    if isinstance(obj, tuple):
        return {_TUPLE_TAG: [_encode(item) for item in obj]}
    if isinstance(obj, list):
        return [_encode(item) for item in obj]
    if isinstance(obj, dict):
        return {str(k): _encode(v) for k, v in obj.items()}
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    # Same conversion format_sse_message would apply (model_dump / dict / str).
    return _encode(_serializer.serialize(obj))


def _decode(obj: Any) -> Any:
    if isinstance(obj, dict):
        if len(obj) == 1 and _TUPLE_TAG in obj:
            return tuple(_decode(item) for item in obj[_TUPLE_TAG])
        return {k: _decode(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decode(item) for item in obj]
    return obj


def dumps_payload(payload: Any) -> str:
    return json.dumps(_encode(payload), separators=(",", ":"))


def loads_payload(data: str) -> Any:
    return _decode(json.loads(data))


class RedisRunBroker(BaseRunBroker):
    """Handle on one run's Redis stream. Cheap to create; holds no state Redis doesn't."""

    def __init__(self, redis: Redis, run_id: str, ttl_seconds: int) -> None:
        self.run_id = run_id
        self._redis = redis
        self._ttl = ttl_seconds
        self._events_key = f"{KEY_PREFIX}{run_id}:events"
        self._finished_key = f"{KEY_PREFIX}{run_id}:finished"
        self._finished_locally = False

    async def put(self, event_id: str, payload: Any) -> None:
        if self._finished_locally:
            logger.warning(f"Attempted to put event {event_id} into finished broker for run {self.run_id}")
            return

        # A Redis outage must not fail the run itself: events still reach Postgres for replay.
        try:
            async with self._redis.pipeline(transaction=False) as pipe:
                pipe.xadd(
                    self._events_key,
                    {"id": event_id, "payload": dumps_payload(payload)},
                    maxlen=STREAM_MAXLEN,
                    approximate=True,
                )
                pipe.expire(self._events_key, self._ttl)
                await pipe.execute()
        except RedisError as e:
            logger.error(f"Failed to publish event {event_id} for run {self.run_id}: {e}")

        if is_end_event(payload):
            await self.mark_finished()

    async def aiter(self) -> AsyncIterator[tuple[str, Any]]:
        last_id = "0-0"
        while True:
            response = await self._redis.xread({self._events_key: last_id}, count=READ_COUNT, block=READ_BLOCK_MS)
            if not response:
                if not await self.is_finished():
                    continue
                # Finished: drain anything written between the blocking read and the check.
                response = await self._redis.xread({self._events_key: last_id}, count=READ_COUNT)
                if not response:
                    return

            for entry_id, fields in response[0][1]:
                last_id = entry_id
                payload = loads_payload(fields["payload"])
                yield fields["id"], payload
                if is_end_event(payload):
                    return

    async def mark_finished(self) -> None:
        self._finished_locally = True
        try:
            await self._redis.set(self._finished_key, "1", ex=self._ttl)
        except RedisError as e:
            logger.error(f"Failed to mark run {self.run_id} finished in Redis: {e}")
        logger.debug(f"Broker for run {self.run_id} marked as finished")

    async def is_finished(self) -> bool:
        if self._finished_locally:
            return True
        return bool(await self._redis.exists(self._finished_key))


class RedisBrokerManager(BaseBrokerManager):
    """Hands out RedisRunBroker handles and relays cancel requests between replicas."""

    def __init__(self, url: str, event_ttl_seconds: int = 3600) -> None:
        # socket_timeout must stay above READ_BLOCK_MS so blocking XREADs don't time out.
        self._redis: Redis = Redis.from_url(
            url,
            decode_responses=True,
            health_check_interval=30,
            socket_connect_timeout=5,
            socket_timeout=10,
        )
        self._ttl = event_ttl_seconds
        self._listener_task: asyncio.Task | None = None

    def get_or_create_broker(self, run_id: str) -> RedisRunBroker:
        return RedisRunBroker(self._redis, run_id, self._ttl)

    def get_broker(self, run_id: str) -> RedisRunBroker:
        # Existence lives in Redis; callers check is_finished() on the handle.
        return RedisRunBroker(self._redis, run_id, self._ttl)

    async def cleanup_broker(self, run_id: str) -> None:
        # Keys expire on their own; just stop live readers waiting on this run.
        await self.get_or_create_broker(run_id).mark_finished()

    async def publish_cancel(self, run_id: str) -> None:
        try:
            await self._redis.publish(CANCEL_CHANNEL, run_id)
        except RedisError as e:
            logger.error(f"Failed to publish cancel for run {run_id}: {e}")

    async def wait_until_finished(self, run_id: str, timeout: float) -> None:
        broker = self.get_broker(run_id)
        with contextlib.suppress(TimeoutError, RedisError):
            async with asyncio.timeout(timeout):
                while not await broker.is_finished():
                    await asyncio.sleep(0.5)

    async def ping(self) -> str:
        try:
            async with asyncio.timeout(0.5):
                await self._redis.ping()
            return "redis_connected"
        except (RedisError, TimeoutError) as e:
            return f"redis_error: {e!r}"

    async def start(self, on_remote_cancel: CancelHandler) -> None:
        try:
            await self._redis.ping()
            logger.info("Redis broker connected")
        except RedisError as e:
            # Don't block startup; the listener keeps retrying and puts will raise until Redis is back.
            logger.error(f"Redis broker not reachable at startup: {e}")
        if self._listener_task is None or self._listener_task.done():
            self._listener_task = asyncio.create_task(self._listen_for_cancels(on_remote_cancel))

    async def stop(self) -> None:
        if self._listener_task and not self._listener_task.done():
            self._listener_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listener_task
        await self._redis.aclose()

    async def _listen_for_cancels(self, on_remote_cancel: CancelHandler) -> None:
        while True:
            try:
                async with self._redis.pubsub() as pubsub:
                    await pubsub.subscribe(CANCEL_CHANNEL)
                    async for message in pubsub.listen():
                        if message.get("type") != "message":
                            continue
                        run_id = message["data"]
                        try:
                            on_remote_cancel(run_id)
                        except Exception as e:
                            logger.error(f"Remote cancel handler failed for run {run_id}: {e}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Redis cancel listener error, reconnecting: {e}")
                await asyncio.sleep(2)
