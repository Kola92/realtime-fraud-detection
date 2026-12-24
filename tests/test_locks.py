"""The two lock files (8c plan review, change 1): Render installs requirements.lock, CI and the
laptop install requirements-dev.lock. Unmarked: runs everywhere."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEV_ONLY = {"iniconfig", "packaging", "pluggy", "pygments", "pytest", "ruff"}


def pins(name: str) -> dict[str, str]:
    lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
    pairs = [line.split("==") for line in lines if line and not line.startswith("#")]
    return {package.lower(): version for package, version in pairs}


def test_the_runtime_lock_has_no_test_or_lint_tools():
    assert not DEV_ONLY & pins("requirements.lock").keys()


def test_the_dev_lock_is_the_runtime_lock_plus_the_dev_tools_at_the_same_versions():
    runtime, dev = pins("requirements.lock"), pins("requirements-dev.lock")
    assert {k: dev[k] for k in runtime} == runtime
    assert dev.keys() - runtime.keys() == DEV_ONLY
