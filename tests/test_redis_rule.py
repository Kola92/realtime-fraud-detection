"""The rules in tests/conftest.py, each run in a throwaway pytest session.

ADR-014 D1 (redis tests skip, error or fail the session), the local-only Redis guard and the
slow-test rule. None of these needs a Redis server, so they run on every machine, the laptop
included.
"""

import uuid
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


PLAIN = """
def test_plain():
    assert True
"""

SLOW = """
import pytest

@pytest.mark.slow
def test_slow():
    assert True
"""

SLOW_SKIPS_ITSELF = """
import pytest

@pytest.mark.slow
def test_slow_skips_for_another_reason():
    pytest.skip("skipped by the test itself")
"""

# Built at run time, so no password-like literal sits in the repo for secret scanners to flag.
FAKE_PASSWORD = f"test-only-{uuid.uuid4().hex}"
REMOTE_URL = f"redis://default:{FAKE_PASSWORD}@db.example.com:6379/0"


@pytest.fixture
def inner(pytester, monkeypatch):
    for name in ("REDIS_URL", "RUN_SLOW_TESTS", "FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS"):
        monkeypatch.delenv(name, raising=False)  # CI sets some of these for the outer run
    pytester.makeconftest(CONFTEST)
    pytester.makeini("[pytest]\nmarkers =\n    redis: needs Redis\n    slow: slow\n")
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


def test_remote_url_stops_the_session_before_any_test_runs(inner, monkeypatch):
    """A non-local REDIS_URL (the demo database, say) must never reach a test that deletes keys."""
    monkeypatch.setenv("REDIS_URL", REMOTE_URL)
    inner.makepyfile(PLAIN)
    result = inner.runpytest()
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*REDIS_URL points at host 'db.example.com', not this machine*"])
    assert FAKE_PASSWORD not in result.stdout.str() + result.stderr.str()
    assert "test_plain" not in result.stdout.str()


def test_the_services_remote_switch_does_not_open_the_suite_to_a_remote_redis(inner, monkeypatch):
    """render.yaml sets FRAUDSVC_ALLOW_REMOTE_REDIS=1 for the hosted service, because Redis
    Cloud is remote by design. That switch is the service's only: the suite has its own,
    FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS, and the service's alone must not let a test reach a
    remote database (step 8c-2 review, section 2)."""
    monkeypatch.setenv("REDIS_URL", REMOTE_URL)
    monkeypatch.setenv("FRAUDSVC_ALLOW_REMOTE_REDIS", "1")
    inner.makepyfile(PLAIN)
    result = inner.runpytest()
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*REDIS_URL points at host 'db.example.com', not this machine*"])
    assert "test_plain" not in result.stdout.str()


def test_remote_url_runs_only_with_the_explicit_opt_in(inner, monkeypatch):
    monkeypatch.setenv("REDIS_URL", REMOTE_URL)
    monkeypatch.setenv("FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS", "1")
    inner.makepyfile(PLAIN)
    result = inner.runpytest()
    result.assert_outcomes(passed=1)


def test_slow_tests_skip_by_default_and_run_when_asked(inner, monkeypatch):
    inner.makepyfile(SLOW)
    result = inner.runpytest()
    result.assert_outcomes(skipped=1)
    assert result.ret == pytest.ExitCode.OK

    monkeypatch.setenv("RUN_SLOW_TESTS", "1")
    result = inner.runpytest()
    result.assert_outcomes(passed=1)


def test_any_skipped_slow_test_fails_the_session_when_slow_tests_are_on(inner, monkeypatch):
    monkeypatch.setenv("RUN_SLOW_TESTS", "1")
    inner.makepyfile(SLOW_SKIPS_ITSELF)
    result = inner.runpytest()
    result.assert_outcomes(skipped=1)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["*RUN_SLOW_TESTS=1 but 1 slow test(s) were skipped*"])
