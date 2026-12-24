"""Seeding the demo's account state, and clearing it at the loop (Chat 2, addendum 2A, 3A, 3D).

Runs in the scorer's thread while it holds the lease and before its loop polls, so it is the
only writer of account state (the one exception recorded in ADR-014). Every batch is fenced
like the dead-letter move: WATCH the lease, check the token, MULTI, write, EXEC. Commands are
paced to at most 60 a second (ADR-014 D5), and the lease is renewed between batches, in the
same thread.
"""

import logging
import time
from collections import deque
from collections.abc import Callable, Iterable

import redis

from fraudsvc.core.features import FeatureExtractor
from fraudsvc.core.models import AccountProfile, TransactionEvent
from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.streams import StreamNames
from fraudsvc.demo.memory_redis import MemoryRedis
from fraudsvc.scorer.lease import Lease, LeaseLostError

log = logging.getLogger(__name__)

SEED_COMMANDS_PER_S = 60
MAX_BATCH_COMMANDS = 60
FENCE_COMMANDS = 4  # WATCH, GET lease, MULTI, EXEC
STATE_PARTS = ("txns", "stats", "devices", "merchants", "countries", "last")
SCAN_COUNT = 100
CLEARED = ("acct:*", "dedupe:*", "fail:*")


class Pacer:
    """Keeps a command rate at or below `per_s` in every one-second window.

    `reserve(n)` is called before sending n commands. It waits until the commands sent in the
    last second plus n fit in `per_s`, then records them. Any one-second window then holds at
    most per_s commands: its last send saw every earlier send of that window in its own
    look-back.
    """

    def __init__(
        self,
        per_s: float = SEED_COMMANDS_PER_S,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.per_s = per_s
        self._clock = clock
        self._sleep = sleep
        self._recent: deque[tuple[float, int]] = deque()
        self.sent = 0
        self.log: list[tuple[float, int]] | None = None  # set to a list to record sends

    def reserve(self, n: int) -> None:
        if n > self.per_s:
            raise ValueError(f"a batch of {n} commands is over the pace of {self.per_s} a second")
        while True:
            now = self._clock()
            while self._recent and self._recent[0][0] <= now - 1.0:
                self._recent.popleft()
            if sum(k for _, k in self._recent) + n <= self.per_s:
                break
            self._sleep(self._recent[0][0] + 1.0 - now)
        self._recent.append((now, n))
        self.sent += n
        if self.log is not None:
            self.log.append((now, n))


def replay(
    profiles: Iterable[AccountProfile], events: Iterable[TransactionEvent], prefix: str
) -> MemoryRedis:
    """Run the warm-up events through RedisStateStore's own code, in memory."""
    memory = MemoryRedis()
    store = RedisStateStore(memory, prefix)  # type: ignore[arg-type]
    for profile in profiles:
        store.put_profile(profile)
    extractor = FeatureExtractor(store)
    for event in events:
        extractor.process(event)
    return memory


def state_commands(memory: MemoryRedis, prefix: str, account: str) -> list[tuple[str, tuple]]:
    """The commands that write one account's state exactly as the replay left it."""
    keys = [f"{prefix}acct:{account}:{part}" for part in STATE_PARTS]
    commands: list[tuple[str, tuple]] = [("delete", tuple(keys))]
    for key in keys:
        raw = key.encode()
        if memory.zsets.get(raw):
            commands.append(("zadd", (key, dict(memory.zsets[raw]))))
        elif memory.hashes.get(raw):
            commands.append(("hset", (key, dict(memory.hashes[raw]))))
    return commands


def _fenced(client: redis.Redis, lease: Lease, commands: list[tuple[str, tuple]]) -> None:
    with client.pipeline(transaction=True) as pipe:
        pipe.watch(lease.key)
        if not lease.holds(pipe.get(lease.key)):
            raise LeaseLostError(f"{lease.key} is no longer held; seeding stopped")
        pipe.multi()
        for name, args in commands:
            if name == "hset":
                pipe.hset(args[0], mapping=args[1])
            elif name == "zadd":
                pipe.zadd(args[0], args[1])
            else:
                getattr(pipe, name)(*args)
        try:
            pipe.execute()
        except redis.WatchError as exc:
            raise LeaseLostError(f"{lease.key} changed during a seeding batch") from exc


def write_batches(
    client: redis.Redis,
    lease: Lease,
    groups: Iterable[list[tuple[str, tuple]]],
    pacer: Pacer,
    renew: Callable[[], None],
) -> None:
    """Write groups of commands (one group per account, never split) in fenced batches of at
    most MAX_BATCH_COMMANDS, paced, renewing the lease between batches."""
    batch: list[tuple[str, tuple]] = []
    for group in groups:
        if len(group) + FENCE_COMMANDS > MAX_BATCH_COMMANDS:
            raise ValueError("one account's commands don't fit a batch")
        if batch and len(batch) + len(group) + FENCE_COMMANDS > MAX_BATCH_COMMANDS:
            pacer.reserve(len(batch) + FENCE_COMMANDS)
            _fenced(client, lease, batch)
            renew()
            batch = []
        batch.extend(group)
    if batch:
        pacer.reserve(len(batch) + FENCE_COMMANDS)
        _fenced(client, lease, batch)
        renew()


def clear(
    client: redis.Redis, names: StreamNames, lease: Lease, pacer: Pacer, renew: Callable[[], None]
) -> int:
    """Delete the account state, dedupe marks and failure counters under the prefix: SCAN,
    never KEYS, paced like seeding. Returns how many keys were deleted."""
    deleted = 0
    for pattern in CLEARED:
        cursor = 0
        while True:
            pacer.reserve(1)
            cursor, keys = client.scan(cursor, match=f"{names.prefix}{pattern}", count=SCAN_COUNT)
            if keys:
                for start in range(0, len(keys), MAX_BATCH_COMMANDS - FENCE_COMMANDS):
                    chunk = keys[start : start + MAX_BATCH_COMMANDS - FENCE_COMMANDS]
                    pacer.reserve(1 + FENCE_COMMANDS)
                    _fenced(client, lease, [("delete", tuple(chunk))])
                    deleted += len(chunk)
            renew()
            if cursor == 0:
                break
    return deleted


def seed(
    client: redis.Redis,
    names: StreamNames,
    lease: Lease,
    profiles: list[AccountProfile],
    warmup: list[TransactionEvent],
    pacer: Pacer,
    renew: Callable[[], None],
) -> None:
    """Clear, write the profiles and the replayed state, and set the cursor last, with the pass
    number on the very first seed. A crash at any point before the cursor is set leaves no
    cursor, so the next start seeds again from the beginning."""
    started = time.monotonic()
    cleared = clear(client, names, lease, pacer, renew)
    memory = replay(profiles, warmup, names.prefix)
    profile_groups = []
    for profile in profiles:
        key = f"{names.prefix}acct:{profile.account_id}:profile"
        profile_groups.append([("hset", (key, memory.hgetall(key)))])
    state_groups = [state_commands(memory, names.prefix, p.account_id) for p in profiles]
    write_batches(client, lease, [*profile_groups, *state_groups], pacer, renew)
    pacer.reserve(2 + FENCE_COMMANDS)
    _fenced(client, lease, [("set", (names.demo_cursor, 0)), ("setnx", (names.demo_pass, 1))])
    log.info(
        "seeded %d accounts from %d warm-up events (%d keys cleared, %d commands) in %.1f s",
        len(profiles),
        len(warmup),
        cleared,
        pacer.sent,
        time.monotonic() - started,
    )
