"""The Redis URL's password never comes back out (8c plan review, change 4).

Kola pastes REDIS_URL into Render, and Render's logs are read by people and tools; the URL
carries the database password. Unmarked: needs no Redis, runs on the laptop and in test-core.
"""

import os
import socket
import struct
import subprocess
import sys
import threading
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
# For the Settings test only: no connection is made.
URL = f"redis://default:{PASSWORD}@127.0.0.1:1/0"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def resetting_port():
    """A port on this machine that accepts each connection and resets it at once, so every
    Redis command fails fast through redis-py's error path on every system. A refused port
    (the first version) is fast on Linux, but Windows retries a refused connect for about 2 s,
    and redis-py's nested retries made the demo take about 60 s to give up there."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    server.settimeout(0.2)
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            # Linger 0: close sends a reset, the same on Linux and Windows.
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    stop.set()
    thread.join(timeout=5)
    server.close()


def test_settings_repr_leaves_the_url_out():
    settings = Settings.from_env({"REDIS_URL": URL})
    assert PASSWORD not in repr(settings)
    assert PASSWORD not in str(settings)
    assert settings.redis_url == URL


@pytest.mark.parametrize("module", ["fraudsvc.demo", "fraudsvc.api"])
def test_no_process_prints_the_password(tmp_path, module, resetting_port):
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
        REDIS_URL=f"redis://default:{PASSWORD}@127.0.0.1:{resetting_port}/0",
        PORT=str(port),
        FRAUDSVC_MODEL_DIR=str(model_dir),
        FRAUDSVC_ACCOUNTS="4",
        FRAUDSVC_DAYS="16",
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", module],
        env=env,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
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
        output, _ = proc.communicate(timeout=60)
    everything = output + "\n".join(bodies)
    if module == "fraudsvc.api":
        assert len(bodies) >= 3, f"the API never answered over HTTP:\n{output}"
    # The connection-error path ran: redis-py names the address in its error ("Error while
    # reading from 127.0.0.1:<port>"). The OS's own wording differs (mistakes row 28), so it
    # isn't checked.
    assert f"127.0.0.1:{resetting_port}" in everything, output
    assert PASSWORD not in everything
