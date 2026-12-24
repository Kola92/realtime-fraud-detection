"""One reader of txn.scored per API process, feeding in-process windows (ADR-016 D2 to D5).

It reads with plain XREAD, never through the scorers' consumer group, so it can't disturb
their pending list. REST answers from its windows, so Redis traffic doesn't grow with the
number of viewers.
"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable

import redis.asyncio
from pydantic import ValidationError

from fraudsvc.core.models import ScoredEvent
from fraudsvc.core.streams import MAXLEN_SCORED, StreamNames

log = logging.getLogger(__name__)

WINDOW_EVENTS = 500
WINDOW_ALERTS = 200
BLOCK_MS = 2000
READ_COUNT = 100
BACKOFF_S = (0.5, 1.0, 2.0, 5.0)
STALL_S = 5.0  # a read that returns this much later than its block time counts as a stall
START_ID = "0-0"
DEFAULT_PASS = 1


def parse_id(entry_id: bytes | str) -> tuple[int, int]:
    text = entry_id.decode() if isinstance(entry_id, bytes) else entry_id
    ms, _, seq = text.partition("-")
    return int(ms), int(seq or 0)


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


class ScoredReader:
    def __init__(
        self,
        client: redis.asyncio.Redis,
        names: StreamNames,
        *,
        block_ms: int = BLOCK_MS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._r = client
        self._names = names
        self._block_ms = block_ms
        self._clock = clock
        self.events: deque[tuple[str, ScoredEvent]] = deque(maxlen=WINDOW_EVENTS)
        self.alerts: deque[tuple[str, ScoredEvent]] = deque(maxlen=WINDOW_ALERTS)
        self.last_id = START_ID
        self.invalid_scored = 0
        self.scored_gaps = 0
        self.healthy = False
        self.listeners: list[Callable[[str, ScoredEvent, int], None]] = []
        # The demo's pass through its timeline (Chat 2, 3B). An entry without a `pass` field
        # (the plain producer, or entries written before the field existed) counts as pass 1.
        self.pass_number = DEFAULT_PASS

    # ------------------------------------------------------------------ reading

    def _accept(self, entry_id: bytes | str, fields: dict) -> None:
        entry = _text(entry_id)
        self.last_id = entry
        raw = fields.get(b"payload", fields.get("payload"))
        try:
            event = ScoredEvent.model_validate_json(raw or b"")
            marker = fields.get(b"pass", fields.get("pass"))
            pass_number = DEFAULT_PASS if marker is None else int(marker)
        except (ValidationError, ValueError):
            self.invalid_scored += 1
            log.warning("invalid txn.scored entry %s skipped", entry)
            return
        if pass_number != self.pass_number:
            # A new pass replays the same accounts from day 14: simulated time jumps back and
            # txn_ids repeat, so the windows start again rather than mix two passes.
            log.info("pass %s begins; clearing the windows", pass_number)
            self.events.clear()
            self.alerts.clear()
            self.pass_number = pass_number
        self.events.append((entry, event))
        if event.flagged:
            self.alerts.append((entry, event))
        for listener in self.listeners:
            listener(entry, event, self.pass_number)

    async def backfill(self) -> int:
        """Load the whole stream (at most MAXLEN_SCORED entries), oldest first. The next read
        starts from the last ID loaded, or 0-0 for an empty stream, never `$`: an entry added
        between the backfill and the first read is then still read."""
        entries = await self._r.xrevrange(self._names.scored, count=MAXLEN_SCORED)
        for entry_id, fields in reversed(entries):
            self._accept(entry_id, fields)
        self.healthy = True
        return len(entries)

    async def read_once(self) -> int:
        """One XREAD from the last ID seen. Returns how many entries arrived."""
        started = self._clock()
        reply = await self._r.xread(
            {self._names.scored: self.last_id}, count=READ_COUNT, block=self._block_ms
        )
        if self._clock() - started > self._block_ms / 1000 + STALL_S:
            await self.check_gap()
        entries = reply[0][1] if reply else []
        for entry_id, fields in entries:
            self._accept(entry_id, fields)
        self.healthy = True
        return len(entries)

    async def check_gap(self) -> bool:
        """After an error or a stall: if the stream's oldest entry is newer than the last one
        this reader saw, entries may have been trimmed past it. Stream IDs are timestamps, not
        a sequence, so this is the only test that works (ADR-016 D4)."""
        if self.last_id == START_ID:
            return False
        first = await self._r.xrange(self._names.scored, count=1)
        if first and parse_id(first[0][0]) > parse_id(self.last_id):
            self.scored_gaps += 1
            log.warning("txn.scored trimmed past the reader at %s", self.last_id)
            return True
        return False

    async def run(self, stop: asyncio.Event) -> None:
        """Backfill, then read until `stop` is set. A Redis error backs off and marks the
        reader unhealthy (so /ready is 503); the windows keep serving what they hold."""
        failures = 0
        backfilled = False
        while not stop.is_set():
            try:
                if not backfilled:
                    await self.backfill()
                    backfilled = True
                elif failures:
                    await self.check_gap()
                await self.read_once()
                failures = 0
            except redis.RedisError as exc:
                self.healthy = False
                delay = BACKOFF_S[min(failures, len(BACKOFF_S) - 1)]
                failures += 1
                log.warning("txn.scored reader: %s; retrying in %.1f s", exc, delay)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
