"""Just enough of Redis, in memory, to run RedisStateStore's own code for seeding.

Seeding replays days 0 to 13 of the demo population. Doing that against the free Redis tier
would take about 200,000 commands (half an hour at 100 ops/sec), so the replay runs here,
through the same RedisStateStore methods, and only the final keys are written to Redis. Because
the same `_stage` code writes the same members, scores and strings, the keys come out byte for
byte as `record()` would leave them in Redis; tests/test_demo_seed.py checks that.

Only the commands RedisStateStore uses are implemented, with Redis's semantics for each:
sorted sets ordered by (score, member), ZREMRANGEBYSCORE inclusive, ZREMRANGEBYRANK with
negative indexes, values stored and returned as bytes.
"""

from collections.abc import Mapping
from typing import Self


def _b(value) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, float):
        return repr(value).encode()
    return str(value).encode()


class MemoryRedis:
    def __init__(self) -> None:
        self.hashes: dict[bytes, dict[bytes, bytes]] = {}
        self.zsets: dict[bytes, dict[bytes, float]] = {}

    # ------------------------------------------------------------ the commands

    def hset(self, key, mapping: Mapping) -> int:
        target = self.hashes.setdefault(_b(key), {})
        added = sum(1 for f in mapping if _b(f) not in target)
        target.update({_b(f): _b(v) for f, v in mapping.items()})
        return added

    def hgetall(self, key) -> dict[bytes, bytes]:
        return dict(self.hashes.get(_b(key), {}))

    def hmget(self, key, *fields) -> list[bytes | None]:
        target = self.hashes.get(_b(key), {})
        return [target.get(_b(f)) for f in fields]

    def hget(self, key, field) -> bytes | None:
        return self.hashes.get(_b(key), {}).get(_b(field))

    def zadd(self, key, mapping: Mapping) -> int:
        target = self.zsets.setdefault(_b(key), {})
        added = sum(1 for m in mapping if _b(m) not in target)
        target.update({_b(m): float(s) for m, s in mapping.items()})
        return added

    def _ordered(self, key) -> list[tuple[bytes, float]]:
        return sorted(self.zsets.get(_b(key), {}).items(), key=lambda kv: (kv[1], kv[0]))

    def zrange(self, key, start, end, withscores=False):
        ordered = self._ordered(key)
        n = len(ordered)
        start = start + n if start < 0 else start
        end = end + n if end < 0 else end
        chosen = ordered[max(start, 0) : end + 1]
        return chosen if withscores else [m for m, _ in chosen]

    def zremrangebyscore(self, key, low, high) -> int:
        lo = float("-inf") if low == "-inf" else float(low)
        hi = float("inf") if high == "+inf" else float(high)
        target = self.zsets.get(_b(key), {})
        gone = [m for m, s in target.items() if lo <= s <= hi]
        for m in gone:
            del target[m]
        return len(gone)

    def zremrangebyrank(self, key, start, end) -> int:
        gone = self.zrange(key, start, end)
        target = self.zsets.get(_b(key), {})
        for m in gone:
            del target[m]
        return len(gone)

    def pipeline(self, transaction: bool = True) -> "MemoryPipeline":
        return MemoryPipeline(self)

    # ------------------------------------------------------------ export

    def keys_with_prefix(self, prefix: str) -> list[bytes]:
        p = prefix.encode()
        return sorted(k for k in (*self.hashes, *self.zsets) if k.startswith(p))


class MemoryPipeline:
    """Immediate until multi() (as after WATCH), then queued until execute()."""

    def __init__(self, client: MemoryRedis) -> None:
        self._client = client
        self._queued: list[tuple[str, tuple, dict]] = []
        self._immediate = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self._queued.clear()

    def watch(self, *keys) -> None:
        self._immediate = True

    def multi(self) -> None:
        self._immediate = False

    def execute(self) -> list:
        results = [getattr(self._client, name)(*a, **kw) for name, a, kw in self._queued]
        self._queued.clear()
        return results

    def __getattr__(self, name):
        command = getattr(self._client, name)

        def call(*args, **kwargs):
            if self._immediate:
                return command(*args, **kwargs)
            self._queued.append((name, args, kwargs))
            return self

        return call
