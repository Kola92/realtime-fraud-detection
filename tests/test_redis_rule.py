"""The ADR-014 D1 rule itself, run in a throwaway pytest session with tests/conftest.py.

These need no Redis server, so they run on every machine, the laptop included.
"""

from pathlib import Path

import pytest

CONFTEST = (Path(__file__).parent / "conftest.py").read_text(encoding="utf-8")

USES_REDIS = """
import pytest

@pytest.mark.redis
def test_needs_redis(redis_client):
    assert redis_client.ping()
"""

SKIPS_ITSELF = """
import pytest

@pytest.mark.redis
def test_skips_for_another_reason():
    pytest.skip("skipped by the test itself")
"""


@pytest.fixture
def inner(pytester):
    pytester.makeconftest(CONFTEST)
    pytester.makeini("[pytest]\nmarkers =\n    redis: needs Redis\n")
    return pytester


def test_unset_url_skips_and_passes(inner, monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    inner.makepyfile(USES_REDIS)
    result = inner.runpytest()
    result.assert_outcomes(skipped=1)
    assert result.ret == pytest.ExitCode.OK


def test_unreachable_server_errors_and_never_skips(inner, monkeypatch):
    """Port 1 on localhost has no server: the run must error, not turn green with skips."""
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    inner.makepyfile(USES_REDIS)
    result = inner.runpytest()
    result.assert_outcomes(errors=1)
    assert result.ret != pytest.ExitCode.OK


def test_any_skipped_redis_test_fails_the_session_when_url_is_set(inner, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    inner.makepyfile(SKIPS_ITSELF)
    result = inner.runpytest()
    result.assert_outcomes(skipped=1)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["*REDIS_URL is set but 1 redis test(s) were skipped*"])
