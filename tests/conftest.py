"""Shared test setup: the Redis rule from ADR-014 D1, the local-only guard and the slow-test rule.

Redis (ADR-014 D1):
- REDIS_URL unset: tests marked `redis` skip (the bank laptop case).
- REDIS_URL set and the server unreachable: those tests error. They never skip.
- REDIS_URL set: the session fails if any `redis` test was skipped, so a green run with
  REDIS_URL set means every Redis test really ran.

Local only (Chat 2, step 7 review): the Redis tests write and delete keys, so REDIS_URL must name
this machine (localhost, 127.0.0.1 or ::1; CI reaches its service container at 127.0.0.1). Any
other host stops the session before a test runs, unless FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS=1.

Slow (BUILD_LOG Entry 18):
- RUN_SLOW_TESTS unset: tests marked `slow` skip, so the laptop budget covers the default run.
- RUN_SLOW_TESTS=1 (CI): the session fails if any `slow` test was skipped.
"""

import os
import uuid
from urllib.parse import urlsplit

import pytest
import redis

from fraudsvc.core.redis_state import RedisStateStore

REDIS_URL_ENV = "REDIS_URL"
ALLOW_REMOTE_ENV = "FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS"
RUN_SLOW_ENV = "RUN_SLOW_TESTS"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Short, because the server is always on this machine; Windows takes about 2 s to refuse a
# closed localhost port and this caps it.
CONNECT_TIMEOUT_S = 0.5


def _redis_url_set() -> bool:
    return bool(os.environ.get(REDIS_URL_ENV))


def _slow_tests_on() -> bool:
    return os.environ.get(RUN_SLOW_ENV) == "1"


# marker -> (is the rule on?, message when a marked test skipped anyway)
_RULES = {
    "redis": (_redis_url_set, "REDIS_URL is set but {n} redis test(s) were skipped (ADR-014 D1):"),
    "slow": (_slow_tests_on, "RUN_SLOW_TESTS=1 but {n} slow test(s) were skipped:"),
}
_SKIPPED = pytest.StashKey[dict]()


def pytest_configure(config):
    config.stash[_SKIPPED] = {marker: [] for marker in _RULES}
    url = os.environ.get(REDIS_URL_ENV)
    if url and os.environ.get(ALLOW_REMOTE_ENV) != "1":
        host = urlsplit(url).hostname
        if host not in LOCAL_HOSTS:
            # Only the host is printed: the URL may carry a password.
            raise pytest.UsageError(
                f"REDIS_URL points at host {host!r}, not this machine. The Redis tests write and "
                f"delete keys, so they only run against localhost, 127.0.0.1 or ::1. Set "
                f"{ALLOW_REMOTE_ENV}=1 to override."
            )


def pytest_collection_modifyitems(config, items):
    if _slow_tests_on():
        return
    skip_slow = pytest.mark.skip(reason=f"slow: set {RUN_SLOW_ENV}=1 to run (CI does)")
    for item in items:
        if item.get_closest_marker("slow") is not None:
            item.add_marker(skip_slow)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.skipped:
        for marker in _RULES:
            if item.get_closest_marker(marker) is not None:
                item.config.stash[_SKIPPED][marker].append(item.nodeid)


def _breaches(config):
    return {
        marker: sorted(set(config.stash[_SKIPPED][marker]))
        for marker, (rule_on, _) in _RULES.items()
        if rule_on() and config.stash[_SKIPPED][marker]
    }


def pytest_sessionfinish(session, exitstatus):
    if _breaches(session.config):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    for marker, nodeids in _breaches(config).items():
        message = _RULES[marker][1].format(n=len(nodeids))
        terminalreporter.write_line(f"FAILED: {message}", red=True)
        for nodeid in nodeids:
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
def redis_prefix(redis_client):
    """A fresh key prefix (test:<uuid4>:). Afterwards SCAN finds every key under that prefix,
    streams included, and DEL removes them; nothing outside the prefix is touched."""
    prefix = f"test:{uuid.uuid4().hex}:"
    yield prefix
    keys = list(redis_client.scan_iter(match=f"{prefix}*", count=1000))
    if keys:
        redis_client.delete(*keys)


@pytest.fixture
def redis_store(redis_client, redis_prefix):
    """A state store under the test's own prefix (see redis_prefix for the cleanup)."""
    return RedisStateStore(redis_client, redis_prefix)


@pytest.fixture(scope="session")
def model(redis_client):
    """A small Isolation Forest fitted on random rows, for the stream tests' mechanics. It
    depends on redis_client so a laptop run skips before scikit-learn is imported. The
    evaluation model in artifacts/ is gitignored, so CI could not load it anyway."""
    import numpy as np
    from sklearn.ensemble import IsolationForest

    from fraudsvc.core.features import FEATURE_NAMES
    from fraudsvc.scorer.model import LiveModel

    rows = np.random.default_rng(7).normal(size=(300, len(FEATURE_NAMES)))
    forest = IsolationForest(n_estimators=20, max_samples=64, random_state=7).fit(rows)
    return LiveModel(forest, threshold=0.55, version="test-model")
