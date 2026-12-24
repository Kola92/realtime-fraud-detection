"""scripts/check_model.py fails a build whose model isn't the evaluated one (Chat 2, 2D).

Unmarked: runs on the laptop too.
"""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest
from apikit import FROZEN_THRESHOLD, card

from fraudsvc.scorer.model import CARD_FILE

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_model.py"


def run(directory):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(directory)], capture_output=True, text=True, check=False
    )


def test_the_evaluated_threshold_passes(tmp_path):
    (tmp_path / CARD_FILE).write_text(json.dumps(asdict(card(FROZEN_THRESHOLD))))
    result = run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "matches" in result.stdout


@pytest.mark.parametrize("threshold", [0.5731525938, 0.6])
def test_another_threshold_fails_the_build(tmp_path, threshold):
    (tmp_path / CARD_FILE).write_text(json.dumps(asdict(card(threshold))))
    result = run(tmp_path)
    assert result.returncode == 1
    assert "not the evaluated 0.573152593859" in result.stderr


def test_a_missing_card_fails_the_build(tmp_path):
    result = run(tmp_path)
    assert result.returncode == 1
    assert "no usable model card" in result.stderr
