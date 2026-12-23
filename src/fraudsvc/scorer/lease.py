"""The scorer lease: one scorer at a time (ADR-014 Amendment 1, Amendment 2).

A scorer takes `scorer:lease` with SET NX PX and a random token, and renews it in its own loop,
between messages. Renewing from a background thread would be wrong: the scorer WATCHes the lease
key in every step (the fence), and a renewal changes that key, so it would abort the scorer's own
EXEC.

Renewal is a compare-and-renew Lua script rather than WATCH/MULTI: one round trip, run
atomically on the server, and no retry loop when the WATCH would fire.
"""

import uuid

import redis

LEASE_TTL_MS = 15_000
RENEW_EVERY_MS = 5_000
# An idle scorer blocks on XREADGROUP for at most this long, so it still renews on time.
BLOCK_MS = 2_000

_RENEW = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


class LeaseHeldError(RuntimeError):
    """Another scorer holds the lease, so this one must not start."""


class LeaseLostError(RuntimeError):
    """This scorer no longer holds the lease. Stop: never dead-lettered, never retried."""


class Lease:
    def __init__(self, client: redis.Redis, key: str, ttl_ms: int = LEASE_TTL_MS) -> None:
        self._r = client
        self.key = key
        self.ttl_ms = ttl_ms
        self.token = uuid.uuid4().hex
        self._renew = client.register_script(_RENEW)
        self._release = client.register_script(_RELEASE)

    def acquire(self) -> None:
        if not self._r.set(self.key, self.token, nx=True, px=self.ttl_ms):
            raise LeaseHeldError(f"{self.key} is held by another scorer")

    def renew(self) -> None:
        if self._renew(keys=[self.key], args=[self.token, self.ttl_ms]) != 1:
            raise LeaseLostError(f"{self.key} was lost before renewal")

    def release(self) -> None:
        self._release(keys=[self.key], args=[self.token])

    def holds(self, value: bytes | str | None) -> bool:
        if isinstance(value, bytes):
            value = value.decode()
        return value == self.token
