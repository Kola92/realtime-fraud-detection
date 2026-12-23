"""Redis implementation of the StateStore Protocol (ADR-010, ADR-014).

Key layout is DATA_MODEL section 4. Every key carries a prefix, so tests and the demo can share
a server without touching each other's keys.

Parity with InMemoryStateStore (ADR-007) is the contract:

- Welford's update runs in Python, not in a Lua script. A Lua `math.log` could round differently
  from Python's, and the parity test compares feature vectors exactly. Floats are written with
  repr(), which round-trips a float exactly.
- The 24 hour window is trimmed with the same rule as the in-memory deque: entries with
  ts <= latest - 24h go.
- Recency sets evict the lowest (last seen, key) first. Redis orders a sorted set by score, then
  by member bytes; InMemoryStateStore breaks ties on the key the same way. Ids are ASCII, so byte
  order and str order agree.
- Within the 24 hour list, events with the same millisecond come back ordered by txn_id rather
  than by arrival. Every feature over that list is a count or an integer sum, so order doesn't
  change any feature.

One writer per account at a time (ADR-014 Amendment 1). v1 runs one scorer consumer (ADR-003);
scaling out shards txn.raw by hash(account_id) so that still holds. record() makes a breach loud:
it WATCHes the account's stats and last keys before reading them and writes in one MULTI/EXEC, so
if another writer changes the account in between, EXEC aborts and record() raises
ConcurrentUpdateError. It never retries, because the retried update would be computed from a stale
snapshot. The scorer (step 7) drops duplicate deliveries with its dedupe key before record(), so a
txn_id is recorded at most once.
"""

from collections.abc import Mapping
from math import log
from types import MappingProxyType

import redis

from fraudsvc.core.models import AccountProfile, TransactionEvent
from fraudsvc.core.state import (
    MAX_COUNTRIES,
    MAX_DEVICES,
    MAX_MERCHANTS,
    WINDOW_24H_MS,
    AccountState,
    ConcurrentUpdateError,
    LastSeen,
    OutOfOrderEventError,
    UnknownAccountError,
    to_ms,
)

_PROFILE_FIELDS = (
    "account_id",
    "created_at",
    "home_country",
    "home_city",
    "home_lat",
    "home_lon",
    "home_tz",
)


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _ms_map(pairs: list[tuple[bytes | str, float]]) -> Mapping[str, int]:
    return MappingProxyType({_text(member): int(score) for member, score in pairs})


class RedisStateStore:
    def __init__(self, client: redis.Redis, prefix: str = "") -> None:
        self._r = client
        self._prefix = prefix

    def _key(self, account_id: str, part: str) -> str:
        return f"{self._prefix}acct:{account_id}:{part}"

    # ------------------------------------------------------------------ profiles

    def put_profile(self, profile: AccountProfile) -> None:
        data = profile.model_dump(mode="json")
        mapping = {
            name: repr(data[name]) if isinstance(data[name], float) else str(data[name])
            for name in _PROFILE_FIELDS
        }
        self._r.hset(self._key(profile.account_id, "profile"), mapping=mapping)

    def get_profile(self, account_id: str) -> AccountProfile:
        raw = self._r.hgetall(self._key(account_id, "profile"))
        if not raw:
            raise UnknownAccountError(account_id)
        # Validated on the way back in: whoever can write to Redis must not be trusted (ADR-014).
        return AccountProfile.model_validate({_text(k): _text(v) for k, v in raw.items()})

    # ------------------------------------------------------------------ state

    def load(self, account_id: str) -> AccountState:
        pipe = self._r.pipeline(transaction=False)
        pipe.zrange(self._key(account_id, "txns"), 0, -1, withscores=True)
        pipe.hmget(self._key(account_id, "stats"), "n", "mean", "m2")
        pipe.zrange(self._key(account_id, "devices"), 0, -1, withscores=True)
        pipe.zrange(self._key(account_id, "merchants"), 0, -1, withscores=True)
        pipe.zrange(self._key(account_id, "countries"), 0, -1, withscores=True)
        pipe.hmget(self._key(account_id, "last"), "ts", "lat", "lon")
        txns, (n, mean, m2), devices, merchants, countries, (ts, lat, lon) = pipe.execute()
        if n is None:
            return AccountState()
        return AccountState(
            txns=tuple(
                (int(score), int(_text(member).rsplit(":", 1)[1])) for member, score in txns
            ),
            n=int(n),
            mean=float(mean),
            m2=float(m2),
            devices=_ms_map(devices),
            merchants=_ms_map(merchants),
            countries=_ms_map(countries),
            last=LastSeen(int(ts), float(lat), float(lon)),
        )

    def watched_keys(self, account_id: str) -> tuple[str, str]:
        """The keys every record() writes: watching both sees any other writer on the account."""
        return self._key(account_id, "stats"), self._key(account_id, "last")

    def record(self, event: TransactionEvent, amount_ngn_minor: int) -> None:
        account = event.account_id
        stats_key, last_key = self.watched_keys(account)
        with self._r.pipeline(transaction=True) as pipe:
            # WATCH before the read: if anyone writes either key before EXEC, EXEC aborts.
            pipe.watch(stats_key, last_key)
            n, mean, m2 = pipe.hmget(stats_key, "n", "mean", "m2")
            last_ts = pipe.hget(last_key, "ts")
            self._stage(
                pipe,
                event,
                amount_ngn_minor,
                0 if n is None else int(n),
                0.0 if mean is None else float(mean),
                0.0 if m2 is None else float(m2),
                None if last_ts is None else int(last_ts),
            )
            try:
                pipe.execute()
            except redis.WatchError as exc:  # no retry: see ConcurrentUpdateError
                raise ConcurrentUpdateError(
                    f"{account}: another writer changed this account during record()"
                ) from exc

    def stage_record(
        self,
        pipe: redis.client.Pipeline,
        event: TransactionEvent,
        amount_ngn_minor: int,
        state: AccountState,
    ) -> None:
        """Queue record()'s writes on a caller's pipeline, from a state the caller loaded.

        For the scorer (step 7): the caller WATCHes watched_keys() before load(), so its whole
        load, score and write step is one optimistic transaction (ADR-014 Amendment 1). The
        pipeline must not be in MULTI yet; this puts it there. Nothing is executed here.
        """
        self._stage(
            pipe,
            event,
            amount_ngn_minor,
            state.n,
            state.mean,
            state.m2,
            None if state.last is None else state.last.ts_ms,
        )

    def _stage(
        self,
        pipe: redis.client.Pipeline,
        event: TransactionEvent,
        amount_ngn_minor: int,
        n: int,
        mean: float,
        m2: float,
        last_ts: int | None,
    ) -> None:
        account = event.account_id
        ts = to_ms(event.occurred_at)
        if last_ts is not None and ts < last_ts:
            raise OutOfOrderEventError(f"{account}: event time moved backwards")

        x = log(amount_ngn_minor)  # Welford, line for line as InMemoryStateStore.record
        n += 1
        delta = x - mean
        mean += delta / n
        m2 += delta * (x - mean)

        stats_key, last_key = self.watched_keys(account)
        pipe.multi()
        txns = self._key(account, "txns")
        pipe.zadd(txns, {f"{event.txn_id}:{amount_ngn_minor}": ts})
        pipe.zremrangebyscore(txns, "-inf", ts - WINDOW_24H_MS)
        pipe.hset(stats_key, mapping={"n": n, "mean": repr(mean), "m2": repr(m2)})
        if event.device_id is not None:
            self._touch(pipe, self._key(account, "devices"), event.device_id, ts, MAX_DEVICES)
        self._touch(pipe, self._key(account, "merchants"), event.merchant_id, ts, MAX_MERCHANTS)
        self._touch(pipe, self._key(account, "countries"), event.geo.country, ts, MAX_COUNTRIES)
        pipe.hset(
            last_key,
            mapping={"ts": ts, "lat": repr(event.geo.lat), "lon": repr(event.geo.lon)},
        )

    @staticmethod
    def _touch(pipe: redis.client.Pipeline, key: str, member: str, ts: int, cap: int) -> None:
        pipe.zadd(key, {member: ts})
        pipe.zremrangebyrank(key, 0, -(cap + 1))
