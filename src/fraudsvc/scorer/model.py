"""The Isolation Forest scorer (ADR-005, ADR-013 D5).

Label-blind like the rest of scorer/: it sees feature rows, never truth and never rule outputs.
scikit-learn and joblib are imported inside the functions that need them, so importing this
module stays cheap for the API and for the truth-boundary test.
"""

import hashlib
import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import numpy as np

from fraudsvc.core.features import FEATURE_NAMES, FEATURE_SCHEMA_HASH, MIN_HISTORY_FOR_ZSCORE

N_ESTIMATORS = 200  # double scikit-learn's default of 100, to steady the far tail of the scores
MAX_SAMPLES = 256  # what "auto" gives at this size, written out
THRESHOLD_QUANTILE = 0.985  # a 1.5% alert rate on validation
CHUNK_ROWS = 50_000
HISTORY_N = FEATURE_NAMES.index("history_n")

MODEL_FILE = "isolation_forest.joblib"
CARD_FILE = "isolation_forest.json"


def warm_rows(x: np.ndarray) -> np.ndarray:
    """Rows whose account already had MIN_HISTORY_FOR_ZSCORE events before this one."""
    return x[:, HISTORY_N] >= MIN_HISTORY_FOR_ZSCORE


def training_matrix(x: np.ndarray, train_rows: np.ndarray) -> np.ndarray:
    """The warm training rows as float32, copied in chunks so no float64 copy is ever made.

    The filter is on a feature, not a label, so fraud hidden in train stays in the fit.
    """
    index = np.flatnonzero(train_rows & warm_rows(x))
    matrix = np.empty((len(index), x.shape[1]), dtype=np.float32)
    for start in range(0, len(index), CHUNK_ROWS):
        matrix[start : start + CHUNK_ROWS] = x[index[start : start + CHUNK_ROWS]]
    return matrix


def fit_isolation_forest(x: np.ndarray, train_rows: np.ndarray, seed: int):
    from sklearn.ensemble import IsolationForest

    model = IsolationForest(n_estimators=N_ESTIMATORS, max_samples=MAX_SAMPLES, random_state=seed)
    return model.fit(training_matrix(x, train_rows))


def anomaly_scores(model, x: np.ndarray) -> np.ndarray:
    """Higher means more anomalous: the negated score_samples, computed in chunks."""
    scores = np.empty(len(x), dtype=np.float64)
    for start in range(0, len(x), CHUNK_ROWS):
        scores[start : start + CHUNK_ROWS] = -model.score_samples(x[start : start + CHUNK_ROWS])
    return scores


def choose_threshold(validation_scores: np.ndarray) -> float:
    """The 98.5th percentile of the validation scores. Callers pass validation rows only."""
    if validation_scores.size == 0:
        raise ValueError("no validation scores")
    if not np.isfinite(validation_scores).all():
        raise ValueError("validation scores must all be finite")
    return float(np.quantile(validation_scores, THRESHOLD_QUANTILE, method="higher"))


def model_alerts(scores: np.ndarray, threshold: float) -> np.ndarray:
    return scores >= threshold


class ModelIntegrityError(RuntimeError):
    """The saved model does not match its card or the running code. Nothing was unpickled."""


@dataclass(frozen=True)
class ModelCard:
    sha256: str
    feature_schema_hash: str
    threshold: float
    seed: int
    train_start: str
    validation_start: str
    test_start: str
    test_end: str
    sklearn_version: str
    numpy_version: str
    n_estimators: int
    max_samples: int


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _running_versions() -> tuple[str, str]:
    import sklearn

    return sklearn.__version__, np.__version__


def save_model(
    model, directory: Path, *, threshold: float, seed: int, split_dates: dict[str, str]
) -> ModelCard:
    import joblib

    directory.mkdir(parents=True, exist_ok=True)
    path = directory / MODEL_FILE
    joblib.dump(model, path)
    sklearn_version, numpy_version = _running_versions()
    card = ModelCard(
        sha256=_sha256(path),
        feature_schema_hash=FEATURE_SCHEMA_HASH,
        threshold=float(threshold),
        seed=seed,
        sklearn_version=sklearn_version,
        numpy_version=numpy_version,
        n_estimators=N_ESTIMATORS,
        max_samples=MAX_SAMPLES,
        **split_dates,
    )
    text = json.dumps(asdict(card), indent=2, sort_keys=True) + "\n"
    (directory / CARD_FILE).write_text(text, encoding="utf-8")
    return card


def read_card(directory: Path) -> ModelCard:
    """The model card alone, without unpickling anything (the API's model endpoint)."""
    raw = json.loads((directory / CARD_FILE).read_text(encoding="utf-8"))
    expected = {f.name for f in fields(ModelCard)}
    if set(raw) != expected:
        raise ModelIntegrityError(f"model card fields differ: {sorted(set(raw) ^ expected)}")
    return ModelCard(**raw)


def load_model(directory: Path):
    """Check everything that can be checked, then unpickle. Fails closed on any mismatch.

    joblib.load runs code from the file, so it is called last, and only on a file this
    project wrote on this machine. The card catches a stale or swapped model file; it is not
    protection against someone who can write to the folder (ADR-013 D5).
    """
    card = read_card(directory)

    path = directory / MODEL_FILE
    if _sha256(path) != card.sha256:
        raise ModelIntegrityError("model file SHA-256 does not match its card")
    if card.feature_schema_hash != FEATURE_SCHEMA_HASH:
        raise ModelIntegrityError("model was trained on a different feature schema")
    running = _running_versions()
    if running != (card.sklearn_version, card.numpy_version):
        raise ModelIntegrityError(
            f"model saved with scikit-learn {card.sklearn_version} and numpy "
            f"{card.numpy_version}, running {running[0]} and {running[1]}"
        )

    import joblib

    return joblib.load(path), card


@dataclass(frozen=True)
class LiveModel:
    """A loaded model as the stream scorer uses it: one row at a time, same maths as batch."""

    model: object
    threshold: float
    version: str

    def score(self, vector) -> float:
        return float(anomaly_scores(self.model, np.asarray([vector], dtype=np.float64))[0])
