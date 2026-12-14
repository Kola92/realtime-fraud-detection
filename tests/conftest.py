"""Shared test setup: the Redis rule from ADR-014 D1.

- REDIS_URL unset: tests that need Redis skip (the bank laptop case).
- REDIS_URL set and the server unreachable: those tests error. They never skip.
- REDIS_URL set: the session fails if any test marked `redis` was skipped, so a green run with
  REDIS_URL set means every Redis test really ran.
"""

import os
import uuid

import pytest
import redis

from fraudsvc.core.redis_state import RedisStateStore

REDIS_URL_ENV = "REDIS_URL"
CONNECT_TIMEOUT_S = 2.0


_SKIPPED = pytest.StashKey[list]()


def pytest_configure(config):
    config.stash[_SKIPPED] = []


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.skipped and item.get_closest_marker("redis") is not None:
        item.config.stash[_SKIPPED].append(item.nodeid)


def pytest_sessionfinish(session, exitstatus):
    if not os.environ.get(REDIS_URL_ENV):
        return
    if session.config.stash[_SKIPPED]:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    if not os.environ.get(REDIS_URL_ENV):
        return
    skipped = sorted(set(config.stash[_SKIPPED]))
    if skipped:
        terminalreporter.write_line(
            f"FAILED: REDIS_URL is set but {len(skipped)} redis test(s) were skipped (ADR-014 D1):",
            red=True,
        )
        for nodeid in skipped:
            terminalreporter.write_line(f"  {nodeid}", red=True)


@pytest.fixture(scope="session")
def redis_client():
    url = os.environ.get(REDIS_URL_ENV)
    if not url:
        pytest.skip(f"{REDIS_URL_ENV} is not set")
    client = redis.Redis.from_url(url, socket_connect_timeout=CONNECT_TIMEOUT_S)
    client.ping()  # unreachable server: ConnectionError, so the test errors instead of skipping
    yield client
    client.close()


@pytest.fixture
def redis_store(redis_client):
    """A store under a fresh key prefix; its keys are deleted afterwards and nothing else is."""
    prefix = f"test:{uuid.uuid4().hex}:"
    yield RedisStateStore(redis_client, prefix)
    keys = list(redis_client.scan_iter(match=f"{prefix}*", count=1000))
    if keys:
        redis_client.delete(*keys)
