"""Settings from the environment and the bounded Redis clients (ADR-014 D5, ADR-016).

Unmarked: none of these connect to Redis, so they run on the laptop too.
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from fraudsvc.core.settings import (
    CONNECTION_CEILING,
    DEFAULT_PORT,
    MAX_RATE_PER_S,
    POOLS,
    Settings,
    SettingsError,
    async_redis_client,
    redis_client,
)

LOCAL = {"REDIS_URL": "redis://127.0.0.1:6379/0"}
ENTRY_POINTS = (
    "fraudsvc.api.__main__",
    "fraudsvc.scorer.__main__",
    "fraudsvc.producer.__main__",
    "fraudsvc.demo.__main__",
)


def clean_env():
    """This process's environment without REDIS_URL or any FRAUDSVC_ setting."""
    return {
        k: v for k, v in os.environ.items() if k != "REDIS_URL" and not k.startswith("FRAUDSVC_")
    }


def settings(**extra):
    return Settings.from_env({**LOCAL, **extra})


def test_defaults_listen_locally_at_one_a_second():
    s = settings()
    assert (s.host, s.port, s.rate_per_s, s.prefix, s.allowed_origins) == (
        "127.0.0.1",
        DEFAULT_PORT,
        1.0,
        "",
        (),
    )
    assert (s.seed, s.accounts, s.days) == (44, 300, 60)


def test_render_port_and_host_are_read():
    s = settings(PORT="10000", FRAUDSVC_HOST="0.0.0.0")
    assert (s.host, s.port) == ("0.0.0.0", 10000)


@pytest.mark.parametrize("port", ["0", "65536", "http"])
def test_bad_port_is_refused(port):
    with pytest.raises(SettingsError, match="PORT"):
        settings(PORT=port)


def test_an_unknown_setting_stops_the_process():
    with pytest.raises(SettingsError, match="FRAUDSVC_RATE_PER_SEC"):
        settings(FRAUDSVC_RATE_PER_SEC="1")


def test_the_test_suites_own_variable_is_allowed():
    settings(FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS="1")


def test_missing_redis_url_is_refused():
    with pytest.raises(SettingsError, match="REDIS_URL is not set"):
        Settings.from_env({})


def test_a_remote_redis_needs_the_explicit_switch():
    remote = {
        "REDIS_URL": f"redis://default:test-only-{uuid.uuid4().hex}@redis-1.example.com:16379/0"
    }
    with pytest.raises(SettingsError, match="FRAUDSVC_ALLOW_REMOTE_REDIS=1"):
        Settings.from_env(remote)
    assert Settings.from_env({**remote, "FRAUDSVC_ALLOW_REMOTE_REDIS": "1"}).redis_url


@pytest.mark.parametrize("rate", ["0", "-1", str(MAX_RATE_PER_S + 0.1), "fast"])
def test_rate_outside_the_measured_range_is_refused(rate):
    with pytest.raises(SettingsError, match="FRAUDSVC_RATE_PER_S"):
        settings(FRAUDSVC_RATE_PER_S=rate)


def test_the_maximum_rate_itself_is_allowed():
    assert settings(FRAUDSVC_RATE_PER_S=str(MAX_RATE_PER_S)).rate_per_s == MAX_RATE_PER_S


def test_origins_are_split_and_stripped():
    s = settings(FRAUDSVC_ALLOWED_ORIGINS=" https://demo.vercel.app , http://localhost:4200 ")
    assert s.allowed_origins == ("https://demo.vercel.app", "http://localhost:4200")


@pytest.mark.parametrize("origin", ["*", "demo.vercel.app", "https://demo.vercel.app/"])
def test_wildcard_and_malformed_origins_are_refused(origin):
    with pytest.raises(SettingsError, match="origin"):
        settings(FRAUDSVC_ALLOWED_ORIGINS=origin)


@pytest.mark.parametrize("name", ["FRAUDSVC_ACCOUNTS", "FRAUDSVC_DAYS"])
def test_population_size_must_be_positive(name):
    with pytest.raises(SettingsError):
        settings(**{name: "0"})


def test_the_pools_together_stay_under_the_connection_ceiling():
    """The demo process opens every pool at once (ADR-014 D5: at most 10 of the 30)."""
    assert sum(POOLS.values()) <= CONNECTION_CEILING


@pytest.mark.parametrize("role", sorted(POOLS))
def test_every_client_has_a_bounded_named_pool(role):
    s = settings()
    for client in (redis_client(s, role), async_redis_client(s, role)):
        pool = client.connection_pool
        assert pool.max_connections == POOLS[role]
        assert pool.connection_kwargs["client_name"] == f"fraudsvc-{role}"


def test_entry_points_start_nothing_when_imported():
    """The truth-boundary test imports every module under api and scorer, so an entry point
    that ran on import would start a server inside the suite. With no REDIS_URL, an unguarded
    main() would exit with status 2 during the import."""
    env = clean_env()
    code = "import importlib\n" + "".join(f"importlib.import_module({m!r})\n" for m in ENTRY_POINTS)
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        check=False,
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("module", ENTRY_POINTS)
def test_an_entry_point_refuses_a_bad_environment(module):
    env = clean_env()
    result = subprocess.run(
        [sys.executable, "-m", module.removesuffix(".__main__")],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2
    assert "REDIS_URL is not set" in result.stderr
