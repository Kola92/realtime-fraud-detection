"""Per-account feature state behind a StateStore interface (ADR-007).

The scorer reads an immutable AccountState snapshot, computes features from it, and only then
records the event. The in-memory store here drives batch training and evaluation; a Redis store
implementing the same Protocol drives live scoring, and a parity test keeps them identical.
"""

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from math import log
from types import MappingProxyType
from typing import Protocol

from fraudsvc.core.models import AccountProfile, TransactionEvent

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
WINDOW_24H_MS = 24 * 3600 * 1000

# Bounded memory per account. The least recently seen entry is evicted first; a tie on last
# seen is broken by the smaller key, which is how a Redis sorted set orders equal scores, so the
# Redis store evicts the same entry (ADR-014). On the step 6 population (845,182 events) no set
# ever reached its cap, so this tie rule changed no feature.
MAX_DEVICES = 50
MAX_MERCHANTS = 200
MAX_COUNTRIES = 20


def to_ms(moment: datetime) -> int:
    """Exact integer milliseconds since the epoch (no float timestamps)."""
    return (moment - EPOCH) // timedelta(milliseconds=1)


class OutOfOrderEventError(ValueError):
    """Raised when an account's events do not arrive in event-time order (ADR-006 limitation)."""


class UnknownAccountError(KeyError):
    """Raised when an event references an account with no stored profile."""


class ConcurrentUpdateError(RuntimeError):
    """Raised when another writer changed an account between record()'s read and its write.

    A correct feature needs one writer per account at a time (ADR-014 Amendment 1), so this is a
    deployment fault to surface, never a conflict to retry: a retry would write an update
    computed from a snapshot that is already stale."""


@dataclass(frozen=True)
class LastSeen:
    ts_ms: int
    lat: float
    lon: float


@dataclass(frozen=True)
class AccountState:
    """Everything the feature function may know about an account before the current event."""

    txns: tuple[tuple[int, int], ...] = ()  # (ts_ms, amount_ngn_minor), last 24h, ascending
    n: int = 0  # count of ln(amount) observations
    mean: float = 0.0
    m2: float = 0.0  # Welford sum of squared deviations
    devices: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    merchants: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    countries: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    last: LastSeen | None = None


def require_in_order(event: TransactionEvent, state: AccountState) -> None:
    """Raise OutOfOrderEventError if event is older than the account's last event.

    Called after load() and before the features, on both paths: the feature function assumes
    time only moves forward, and an older event would otherwise fail inside it with a maths
    error instead of this error. An equal timestamp is in order (ADR-006)."""
    if state.last is not None and to_ms(event.occurred_at) < state.last.ts_ms:
        raise OutOfOrderEventError(f"{event.account_id}: event time moved backwards")


class StateStore(Protocol):
    def put_profile(self, profile: AccountProfile) -> None: ...

    def get_profile(self, account_id: str) -> AccountProfile:
        """Raises UnknownAccountError when the account has no profile."""
        ...

    def load(self, account_id: str) -> AccountState: ...

    def record(self, event: TransactionEvent, amount_ngn_minor: int) -> None:
        """Fold the event into state. Called only after the event has been scored."""
        ...


@dataclass
class _Mutable:
    txns: deque[tuple[int, int]] = field(default_factory=deque)
    n: int = 0
    mean: float = 0.0
    m2: float = 0.0
    devices: dict[str, int] = field(default_factory=dict)
    merchants: dict[str, int] = field(default_factory=dict)
    countries: dict[str, int] = field(default_factory=dict)
    last: LastSeen | None = None


def _touch(seen: dict[str, int], key: str, ts_ms: int, cap: int) -> None:
    seen[key] = ts_ms
    if len(seen) > cap:
        del seen[min(seen, key=lambda k: (seen[k], k))]


class InMemoryStateStore:
    def __init__(self) -> None:
        self._profiles: dict[str, AccountProfile] = {}
        self._state: dict[str, _Mutable] = {}

    def put_profile(self, profile: AccountProfile) -> None:
        self._profiles[profile.account_id] = profile

    def get_profile(self, account_id: str) -> AccountProfile:
        try:
            return self._profiles[account_id]
        except KeyError:
            raise UnknownAccountError(account_id) from None

    def load(self, account_id: str) -> AccountState:
        s = self._state.get(account_id)
        if s is None:
            return AccountState()
        return AccountState(
            txns=tuple(s.txns),
            n=s.n,
            mean=s.mean,
            m2=s.m2,
            devices=MappingProxyType(dict(s.devices)),
            merchants=MappingProxyType(dict(s.merchants)),
            countries=MappingProxyType(dict(s.countries)),
            last=s.last,
        )

    def record(self, event: TransactionEvent, amount_ngn_minor: int) -> None:
        s = self._state.setdefault(event.account_id, _Mutable())
        ts = to_ms(event.occurred_at)
        if s.last is not None and ts < s.last.ts_ms:
            raise OutOfOrderEventError(f"{event.account_id}: event time moved backwards")

        s.txns.append((ts, amount_ngn_minor))
        while s.txns and s.txns[0][0] <= ts - WINDOW_24H_MS:
            s.txns.popleft()

        x = log(amount_ngn_minor)  # Welford running mean and variance of ln(amount)
        s.n += 1
        delta = x - s.mean
        s.mean += delta / s.n
        s.m2 += delta * (x - s.mean)

        if event.device_id is not None:
            _touch(s.devices, event.device_id, ts, MAX_DEVICES)
        _touch(s.merchants, event.merchant_id, ts, MAX_MERCHANTS)
        _touch(s.countries, event.geo.country, ts, MAX_COUNTRIES)
        s.last = LastSeen(ts, event.geo.lat, event.geo.lon)
