"""Process settings from the environment, and the bounded Redis clients (ADR-014 D5, ADR-016).

Every entry point (`python -m fraudsvc.api`, `fraudsvc.scorer`, `fraudsvc.producer`) reads one
`Settings` from the environment. Any `FRAUDSVC_*` variable it doesn't know stops the process,
so a misspelt name can't fall back to a default without anyone noticing.

Every Redis client a process opens comes from `redis_client()` or `async_redis_client()`, which
set `max_connections` from `POOLS`. The free Redis tier allows 30 connections; ADR-014 D5 keeps
this project to at most 10.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import redis
import redis.asyncio

PREFIX = "FRAUDSVC_"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Read by tests/conftest.py, not by the services, but allowed so setting it breaks nothing.
TEST_ONLY_VARIABLES = frozenset({"FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS"})
KNOWN_VARIABLES = frozenset(
    {
        "FRAUDSVC_PREFIX",
        "FRAUDSVC_HOST",
        "FRAUDSVC_ALLOWED_ORIGINS",
        "FRAUDSVC_RATE_PER_S",
        "FRAUDSVC_MODEL_DIR",
        "FRAUDSVC_ALLOW_REMOTE_REDIS",
        "FRAUDSVC_SEED",
        "FRAUDSVC_ACCOUNTS",
        "FRAUDSVC_DAYS",
        "FRAUDSVC_DAILY_EVENT_CAP",
        "FRAUDSVC_DAILY_MESSAGE_CAP",
        "FRAUDSVC_DAILY_REST_BYTES",
    }
)

# Measured in step 8a commit 5 (ADR-014 Amendment 6): 60 ops/sec leaves room for about 1.8 events
# a second after the idle loops and the API, so 1.5 keeps a margin.
MAX_RATE_PER_S = 1.5
DEFAULT_PORT = 8000
# Daily caps that keep the demo inside both providers' 5 GB a month with room for MedTrack on the
# same Render workspace (ADR-015 D3 and the budget, as measured in step 8a commit 5).
DAILY_EVENT_CAP = 5_000
DAILY_MESSAGE_CAP = 30_000
DAILY_REST_BYTES = 15_000_000
DEFAULT_MODEL_DIR = Path(__file__).resolve().parents[3] / "artifacts"

# Connections per process role. The demo process runs api, scorer and producer together.
POOLS = {"api": 3, "scorer": 2, "producer": 2}
CONNECTION_CEILING = 10
CONNECT_TIMEOUT_S = 5.0


class SettingsError(ValueError):
    """The environment doesn't describe a process that may start."""


@dataclass(frozen=True)
class Settings:
    # The URL carries the database password, so it is left out of repr (and of any log line or
    # error that prints the settings): 8c plan review, change 4.
    redis_url: str = field(repr=False)
    prefix: str = ""
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    allowed_origins: tuple[str, ...] = ()
    rate_per_s: float = 1.0
    model_dir: Path = DEFAULT_MODEL_DIR
    seed: int = 44
    accounts: int = 300
    days: int = 60
    daily_event_cap: int = DAILY_EVENT_CAP
    daily_message_cap: int = DAILY_MESSAGE_CAP
    daily_rest_bytes: int = DAILY_REST_BYTES

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        unknown = sorted(
            name
            for name in env
            if name.startswith(PREFIX)
            and name not in KNOWN_VARIABLES
            and name not in TEST_ONLY_VARIABLES
        )
        if unknown:
            raise SettingsError(f"unknown settings: {', '.join(unknown)}")

        url = env.get("REDIS_URL", "")
        if not url:
            raise SettingsError("REDIS_URL is not set")
        host = urlsplit(url).hostname
        if host not in LOCAL_HOSTS and env.get("FRAUDSVC_ALLOW_REMOTE_REDIS") != "1":
            raise SettingsError(
                f"REDIS_URL points at {host!r}, not this machine; "
                "set FRAUDSVC_ALLOW_REMOTE_REDIS=1 to use it"
            )

        rate = _number(env, "FRAUDSVC_RATE_PER_S", float, 1.0)
        if not 0 < rate <= MAX_RATE_PER_S:
            raise SettingsError(f"FRAUDSVC_RATE_PER_S must be above 0 and at most {MAX_RATE_PER_S}")

        origins = tuple(
            o.strip() for o in env.get("FRAUDSVC_ALLOWED_ORIGINS", "").split(",") if o.strip()
        )
        for origin in origins:
            if origin == "*" or not origin.startswith(("https://", "http://")):
                raise SettingsError(f"allowed origin {origin!r} must be an exact http(s) origin")
            if origin.endswith("/"):
                raise SettingsError(f"allowed origin {origin!r} must not end with '/'")

        port = _number(env, "PORT", int, DEFAULT_PORT)
        if not 0 < port < 65536:
            raise SettingsError("PORT must be between 1 and 65535")

        settings = cls(
            redis_url=url,
            prefix=env.get("FRAUDSVC_PREFIX", ""),
            host=env.get("FRAUDSVC_HOST", "127.0.0.1"),
            port=port,
            allowed_origins=origins,
            rate_per_s=rate,
            model_dir=Path(env.get("FRAUDSVC_MODEL_DIR", str(DEFAULT_MODEL_DIR))),
            seed=_number(env, "FRAUDSVC_SEED", int, 44),
            accounts=_number(env, "FRAUDSVC_ACCOUNTS", int, 300),
            days=_number(env, "FRAUDSVC_DAYS", int, 60),
            daily_event_cap=_number(env, "FRAUDSVC_DAILY_EVENT_CAP", int, DAILY_EVENT_CAP),
            daily_message_cap=_number(env, "FRAUDSVC_DAILY_MESSAGE_CAP", int, DAILY_MESSAGE_CAP),
            daily_rest_bytes=_number(env, "FRAUDSVC_DAILY_REST_BYTES", int, DAILY_REST_BYTES),
        )
        if settings.accounts <= 0 or settings.days <= 0:
            raise SettingsError("FRAUDSVC_ACCOUNTS and FRAUDSVC_DAYS must be positive")
        caps = {
            "FRAUDSVC_DAILY_EVENT_CAP": (settings.daily_event_cap, DAILY_EVENT_CAP),
            "FRAUDSVC_DAILY_MESSAGE_CAP": (settings.daily_message_cap, DAILY_MESSAGE_CAP),
            "FRAUDSVC_DAILY_REST_BYTES": (settings.daily_rest_bytes, DAILY_REST_BYTES),
        }
        for name, (value, ceiling) in caps.items():
            if not 0 < value <= ceiling:
                raise SettingsError(f"{name} must be above 0 and at most {ceiling} (ADR-015)")
        return settings


def _number(env: Mapping[str, str], name: str, kind: type, default):
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        return kind(raw)
    except ValueError:
        raise SettingsError(f"{name} must be a {kind.__name__}, got {raw!r}") from None


def redis_client(settings: Settings, role: str) -> redis.Redis:
    """A synchronous client whose pool holds at most POOLS[role] connections."""
    return redis.Redis.from_url(
        settings.redis_url,
        max_connections=POOLS[role],
        client_name=f"fraudsvc-{role}",
        socket_connect_timeout=CONNECT_TIMEOUT_S,
    )


def async_redis_client(settings: Settings, role: str) -> redis.asyncio.Redis:
    """An asyncio client whose pool holds at most POOLS[role] connections."""
    return redis.asyncio.Redis.from_url(
        settings.redis_url,
        max_connections=POOLS[role],
        client_name=f"fraudsvc-{role}",
        socket_connect_timeout=CONNECT_TIMEOUT_S,
    )
