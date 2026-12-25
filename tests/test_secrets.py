"""The Redis URL's password never comes back out (8c plan review, change 4).

Kola pastes REDIS_URL into Render, and Render's logs are read by people and tools; the URL
carries the database password. Unmarked: needs no Redis, runs on the laptop and in test-core.
"""

import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import numpy as np
import pytest
from sklearn.ensemble import IsolationForest

from fraudsvc.core.features import FEATURE_NAMES
from fraudsvc.core.settings import Settings
from fraudsvc.scorer.model import save_model

ROOT = Path(__file__).resolve().parents[1]
# Made fresh on every run, so no password-like literal sits in the repo for secret scanners to
# flag (GitGuardian flagged the earlier fixed string in 0f94b63; it was never a real credential).
PASSWORD = f"test-only-{uuid.uuid4().hex}"
# A refused port on this machine: every connection fails fast, through redis-py's error path.
URL = f"redis://default:{PASSWORD}@127.0.0.1:1/0"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_settings_repr_leaves_the_url_out():
    settings = Settings.from_env({"REDIS_URL": URL})
    assert PASSWORD not in repr(settings)
    assert PASSWORD not in str(settings)
    assert settings.redis_url == URL


@pytest.mark.parametrize("module", ["fraudsvc.demo", "fraudsvc.api"])
def test_no_process_prints_the_password(tmp_path, module):
    """Starts the entry point against a Redis it can't reach, reads /health, /ready and
    /api/v1/stats while it answers, and checks the password is in none of them, nor in the
    process's own output, start-up and connection errors included. The demo exits at start
    when Redis is unreachable (its seeding needs Redis), so only the API is asked over HTTP."""
    rng = np.random.default_rng(0)
    forest = IsolationForest(n_estimators=5, random_state=0).fit(
        rng.normal(size=(64, len(FEATURE_NAMES)))
    )
    model_dir = tmp_path / "model"
    save_model(
        forest,
        model_dir,
        threshold=0.5,
        seed=0,
        split_dates={
            "train_start": "2026-01-05",
            "validation_start": "2026-02-04",
            "test_start": "2026-02-14",
            "test_end": "2026-03-06",
        },
    )
    port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FRAUDSVC_", "REDIS_URL"))}
    env.update(
        REDIS_URL=URL,
        PORT=str(port),
        FRAUDSVC_MODEL_DIR=str(model_dir),
        FRAUDSVC_ACCOUNTS="4",
        FRAUDSVC_DAYS="16",
    )
    # Output goes to a file, not a pipe: the demo's start-up traceback is about 5 KB, more than a
    # Windows pipe holds, so with nobody reading the pipe the demo blocked writing it, never
    # exited, and was stopped at the 60 s deadline with its last line unwritten.
    log_path = tmp_path / "output.txt"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", module],
            env=env,
            cwd=ROOT,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    bodies = []
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and proc.poll() is None:
            for path in ("/health", "/ready", "/api/v1/stats"):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
                        bodies.append(r.read().decode())
                except urllib.error.HTTPError as exc:
                    bodies.append(exc.read().decode())
                except OSError:
                    pass
            if len(bodies) >= 3:
                break
            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=60)
    output = log_path.read_text(encoding="utf-8", errors="replace")
    everything = output + "\n".join(bodies)
    if module == "fraudsvc.api":
        assert len(bodies) >= 3, f"the API never answered over HTTP:\n{output}"
    # The connection-error path ran: redis-py names the refused address. Its error number is the
    # OS's own ("Error 111" on Linux, 10061 or 22 on Windows; mistakes row 28), so it isn't checked.
    assert "connecting to 127.0.0.1:1" in everything, output
    assert PASSWORD not in everything
