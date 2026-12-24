"""Fail a build whose freshly trained model isn't the evaluated one (Chat 2, addendum 2D).

Render's build command trains with scripts/train_model.py, then runs this. It exits 1 unless
the model card's threshold equals the threshold the ADR-013 metrics were measured at, to 12
significant digits, so a changed library or generator can't ship a model the published
numbers don't describe.

    python scripts/check_model.py [MODEL_DIR]   # default: artifacts/
"""

import json
import sys
from pathlib import Path

from fraudsvc.api.app import METRICS_FILE, threshold_text
from fraudsvc.scorer.model import ModelIntegrityError, read_card

DEFAULT_DIR = Path(__file__).resolve().parents[1] / "artifacts"


def main(argv: list[str]) -> int:
    directory = Path(argv[1]) if len(argv) > 1 else DEFAULT_DIR
    expected = json.loads(METRICS_FILE.read_text(encoding="utf-8"))["threshold"]
    try:
        card = read_card(directory)
    except (FileNotFoundError, ModelIntegrityError, json.JSONDecodeError) as exc:
        print(f"check_model: no usable model card in {directory}: {exc}", file=sys.stderr)
        return 1
    actual = threshold_text(card.threshold)
    if actual != expected:
        print(
            f"check_model: threshold {actual} is not the evaluated {expected}; "
            "the offline metrics don't describe this model",
            file=sys.stderr,
        )
        return 1
    print(f"check_model: threshold {actual} matches the evaluated model")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
