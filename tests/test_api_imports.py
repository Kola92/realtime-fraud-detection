"""The API's server and socket libraries are importable here (ADR-016 D9).

Unmarked, so it runs on the laptop too: a pass there shows the laptop's venv already has
fastapi, uvicorn and websockets from requirements.lock, which the API tests use instead of
httpx.
"""

import importlib
from pathlib import Path

import pytest

LOCK = Path(__file__).resolve().parents[1] / "requirements.lock"


@pytest.mark.parametrize("name", ["fastapi", "uvicorn", "websockets.sync.client"])
def test_api_libraries_import(name):
    importlib.import_module(name)


def test_the_lock_has_no_httpx():
    """Adding httpx would mean a new install on the laptop; the tests use a real server."""
    names = {
        line.split("==")[0].strip().lower()
        for line in LOCK.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert "uvicorn" in names
    assert "httpx" not in names
