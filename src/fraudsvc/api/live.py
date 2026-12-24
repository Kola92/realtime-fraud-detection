"""The live side of the API: WebSocket viewers, the daily caps and the REST byte budget
(ADR-015 D3 and its budget, ADR-016 D7).

One reader feeds a `Hub`. The hub copies each event into every viewer's own bounded queue and
never waits on a viewer: a full queue removes that viewer and signals its own task to close it.
Counts that must survive a restart (messages sent, REST bytes, events published) are kept in
memory and flushed to Redis every refresh, so a restart picks up the day's totals.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

import redis.asyncio
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect

from fraudsvc.api.schemas import SlimEvent
from fraudsvc.core.models import ScoredEvent
from fraudsvc.core.streams import StreamNames

log = logging.getLogger(__name__)

MAX_VIEWERS = 20
QUEUE_SIZE = 256
# 20, not 50: each snapshot event counts toward the daily message cap, so 50 allowed at most
# 600 page views a day and 20 allows about 1,500 (ADR-016 D7, step 8b review change 1).
SNAPSHOT_EVENTS = 20
REFRESH_S = 30.0
ACTIVE_TTL_S = 90
COUNTER_TTL_S = 48 * 3600
CLOSE_TIMEOUT_S = 1.0
CLOSE_TRY_AGAIN = 1013  # the viewer was too slow, or the viewer limit was reached
CLOSE_LIMIT = 1000  # normal close after {"type": "limit"}: the client must not reconnect
REST_EXEMPT = frozenset({"/health", "/ready"})


def utc_day(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y%m%d")


def slim_json(entry_id: str, event: ScoredEvent) -> dict:
    """One event as a viewer gets it: no features and no version fields (ADR-015 D3)."""
    slim = SlimEvent.model_validate(event.model_dump(include=set(SlimEvent.model_fields)))
    return {"id": entry_id, "event": slim.model_dump(mode="json")}


class DailyCounter:
    """A per-UTC-day count, kept in memory and flushed to Redis with INCRBY.

    `total` is what Redis held at the last flush plus what this process added since, so a
    restart starts from the day's flushed total, not from zero.
    """

    def __init__(self, key_for: Callable[[str], str]) -> None:
        self._key_for = key_for
        self.day = ""
        self.flushed = 0
        self.pending = 0

    def roll(self, day: str) -> None:
        if day != self.day:
            self.day, self.flushed, self.pending = day, 0, 0

    def add(self, n: int) -> None:
        self.pending += n

    @property
    def total(self) -> int:
        return self.flushed + self.pending

    async def flush(self, client: redis.asyncio.Redis) -> None:
        delta, self.pending = self.pending, 0
        key = self._key_for(self.day)
        try:
            async with client.pipeline(transaction=True) as pipe:
                pipe.incrby(key, delta)
                pipe.expire(key, COUNTER_TTL_S)
                total, _ = await pipe.execute()
        except redis.RedisError:
            self.pending += delta  # try again at the next refresh
            raise
        self.flushed = int(total)


class Viewer:
    def __init__(self, websocket: WebSocket) -> None:
        self.websocket = websocket
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self.kicked = asyncio.Event()
        self.close_code = CLOSE_TRY_AGAIN
        self.limited = False


class Hub:
    def __init__(
        self,
        names: StreamNames,
        *,
        message_cap: int,
        event_cap: int,
        max_viewers: int = MAX_VIEWERS,
        today: Callable[[], str] = utc_day,
    ) -> None:
        self.viewers: set[Viewer] = set()
        self.messages = DailyCounter(names.demo_messages)
        self.published = DailyCounter(names.demo_published)  # read only: the producer counts
        self.message_cap = message_cap
        self.event_cap = event_cap
        self.max_viewers = max_viewers
        self.today = today

    def roll(self) -> None:
        """Move the counters to today. Called before every count, so a count is never added to
        yesterday's total and then reset."""
        day = self.today()
        self.messages.roll(day)
        self.published.roll(day)

    def limited(self) -> bool:
        self.roll()
        return self.messages.total >= self.message_cap or self.published.total >= self.event_cap

    def join(self, viewer: Viewer, window: Iterable[tuple[str, ScoredEvent]]) -> list[dict]:
        """Take the snapshot and register the viewer's queue with no await between them, so no
        event can fall between the snapshot and the first live message (ADR-016 D7)."""
        snapshot = [slim_json(entry, event) for entry, event in list(window)[-SNAPSHOT_EVENTS:]]
        self.viewers.add(viewer)
        return snapshot

    def leave(self, viewer: Viewer) -> None:
        self.viewers.discard(viewer)

    def drop(self, viewer: Viewer, *, limit: bool = False) -> None:
        """Remove a viewer and signal its own task to close it. Never waits on the viewer."""
        self.viewers.discard(viewer)
        if limit:
            viewer.limited = True
            viewer.close_code = CLOSE_LIMIT
        viewer.kicked.set()

    def broadcast(self, entry_id: str, event: ScoredEvent, pass_number: int = 1) -> None:
        """Called by the reader for every validated event. Synchronous: it can't wait."""
        if not self.viewers:
            return
        message = json.dumps({"type": "event", "pass": pass_number, **slim_json(entry_id, event)})
        for viewer in list(self.viewers):
            try:
                viewer.queue.put_nowait(message)
            except asyncio.QueueFull:
                log.info("dropping a slow viewer")
                self.drop(viewer)

    def count(self, n: int) -> None:
        self.roll()
        self.messages.add(n)
        if self.limited():
            self.limit_all()

    def limit_all(self) -> None:
        for viewer in list(self.viewers):
            self.drop(viewer, limit=True)

    async def refresh(self, client: redis.asyncio.Redis, names: StreamNames) -> None:
        """Every REFRESH_S: mark the demo active while there are viewers, flush the message
        count, read the day's published count, and disconnect everyone at a cap."""
        self.roll()
        if self.viewers:
            await client.set(names.demo_active, "1", ex=ACTIVE_TTL_S)
        await self.messages.flush(client)
        raw = await client.get(names.demo_published(self.published.day))
        self.published.flushed = int(raw or 0)
        if self.limited():
            self.limit_all()


async def _close(viewer: Viewer) -> None:
    """Close with a short timeout: a client that never reads can't hold the server."""
    with contextlib.suppress(Exception):
        if viewer.limited:
            await asyncio.wait_for(
                viewer.websocket.send_text(json.dumps({"type": "limit"})), CLOSE_TIMEOUT_S
            )
        await asyncio.wait_for(viewer.websocket.close(code=viewer.close_code), CLOSE_TIMEOUT_S)


async def send_loop(viewer: Viewer, hub: Hub) -> None:
    """The viewer's own task: drain its queue until it is kicked, then close it."""
    try:
        while not viewer.kicked.is_set():
            get = asyncio.ensure_future(viewer.queue.get())
            kicked = asyncio.ensure_future(viewer.kicked.wait())
            done, _ = await asyncio.wait({get, kicked}, return_when=asyncio.FIRST_COMPLETED)
            if get not in done:
                get.cancel()
                break
            kicked.cancel()
            await asyncio.wait_for(viewer.websocket.send_text(get.result()), CLOSE_TIMEOUT_S * 5)
            hub.count(1)
    except (TimeoutError, RuntimeError, WebSocketDisconnect):
        hub.drop(viewer)
    finally:
        await _close(viewer)


async def receive_loop(websocket: WebSocket) -> None:
    """Read and ignore what the client sends ({"type": "hb"} keeps the host awake, ADR-015
    D2). uvicorn closes a message over ws_max_size with 1009 before it reaches here."""
    while True:
        await websocket.receive_text()


class RestBudget:
    """A global daily budget of REST response bytes, counted after compression (ADR-015).

    Outermost of the API's own middleware except CORS, so it counts the gzipped bytes. Past the
    budget every REST path except /health and /ready answers 429 until the next UTC day.
    """

    def __init__(self, app: ASGIApp, counter: DailyCounter, cap: int, today: Callable[[], str]):
        self.app = app
        self.counter = counter
        self.cap = cap
        self.today = today

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in REST_EXEMPT:
            await self.app(scope, receive, send)
            return
        self.counter.roll(self.today())
        if self.counter.total >= self.cap:
            body = b'{"detail":"the daily demo limit is reached; it resets at 00:00 UTC"}'
            self.counter.add(len(body))
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        async def counting_send(message: Message) -> None:
            if message["type"] == "http.response.body":
                self.counter.add(len(message.get("body", b"")))
            await send(message)

        await self.app(scope, receive, counting_send)
