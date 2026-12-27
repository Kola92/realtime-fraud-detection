"""The step 6 evaluation harness and the Isolation Forest scorer (ADR-013 D3 to D5).

Small configs only (the review's ruling: at most 200 accounts and 20 days, module-scoped fixtures).
The 6,000-account run lives in the evaluation script, never here.
"""

import json
from datetime import datetime

import numpy as np
import pytest

from fraudsvc.core.features import FEATURE_NAMES, MIN_HISTORY_FOR_ZSCORE, FeatureExtractor
from fraudsvc.core.rules import RULES_VERSION, Severity, evaluate_rules
from fraudsvc.core.state import InMemoryStateStore, _Mutable, to_ms
from fraudsvc.evaluation.harness import (
    NORMAL,
    RULE_CODES,
    SCENARIOS,
    Split,
    SplitPlan,
    _Columns,
    freeze_threshold,
    score_accounts,
)
from fraudsvc.producer.injection import inject, inject_account, injection_seeds
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.scorer import model as scorer
from fraudsvc.scorer.model import (
    THRESHOLD_QUANTILE,
    ModelIntegrityError,
    anomaly_scores,
    choose_threshold,
    fit_isolation_forest,
    load_model,
    model_alerts,
    save_model,
    training_matrix,
    warm_rows,
)

PARITY = GeneratorConfig(n_accounts=50, days=20)
SMALL = GeneratorConfig(n_accounts=200, days=20)
SMALL_PLAN = SplitPlan(train_days=10, validation_days=4)
HISTORY_N = FEATURE_NAMES.index("history_n")


# --- Parity: the per-account path against the merged stream (ADR-013 D4) ---


def merged_rows(config):
    """The step 5 path: one store, the global stream merged by time."""
    population = build_population(config)
    traffic = inject(population, config)
    profiles = {hp.profile.account_id: hp.profile for hp in population}
    store = InMemoryStateStore()
    for profile in profiles.values():
        store.put_profile(profile)
    extractor = FeatureExtractor(store)
    rows = []
    for event in traffic.events:
        vector = extractor.process(event)
        verdict = evaluate_rules(event, profiles[event.account_id], vector)
        bits = sum(
            1 << RULE_CODES.index(h.code) for h in verdict.hits if h.severity is Severity.HIGH
        )
        rows.append(((to_ms(event.occurred_at), str(event.txn_id)), vector, verdict.flagged, bits))
    rows.sort(key=lambda r: r[0])
    return traffic, rows


def sorted_by_key(scored):
    keys = list(zip(scored.time_ms.tolist(), scored.txn_ids, strict=True))
    order = sorted(range(len(keys)), key=keys.__getitem__)
    return [keys[i] for i in order], np.array(order)


@pytest.fixture(scope="module")
def parity():
    traffic, merged = merged_rows(PARITY)
    scored = score_accounts(PARITY, keep_txn_ids=True)
    keys, order = sorted_by_key(scored)
    return traffic, merged, scored, keys, order


def test_per_account_path_matches_merged_stream(parity):
    _, merged, scored, keys, order = parity
    assert len(scored) == len(merged) > 2000
    assert keys == [r[0] for r in merged]
    assert np.array_equal(scored.features[order], np.array([r[1] for r in merged]))
    assert scored.rule_flag[order].tolist() == [r[2] for r in merged]
    assert scored.rule_codes[order].tolist() == [r[3] for r in merged]


def test_each_account_keeps_its_own_event_order_in_the_merged_stream(parity):
    """The review's watch item 1: both paths feed an account its events in the same order, ties
    included (normal before injected, ADR-012), because the merged stream is a stable merge of
    the very tuples the per-account path iterates."""
    traffic = parity[0]
    population = build_population(PARITY)
    by_account: dict[str, list] = {hp.profile.account_id: [] for hp in population}
    for event in traffic.events:
        by_account[event.account_id].append(event)
    for hp, seed in zip(population, injection_seeds(PARITY), strict=True):
        assert tuple(by_account[hp.profile.account_id]) == inject_account(hp, PARITY, seed).events


def test_labels_match_the_truth_store(parity):
    traffic, _, scored, _, _ = parity
    truth = {str(txn_id): record for txn_id, record in traffic.truth.items()}
    for txn_id, code, fraud in zip(scored.txn_ids, scored.scenario, scored.is_fraud, strict=True):
        if code == NORMAL:
            assert txn_id not in truth
            continue
        assert SCENARIOS[code] is truth[txn_id].scenario
        assert bool(fraud) is truth[txn_id].is_fraud
    assert (scored.scenario != NORMAL).sum() == len(truth) > 0


class WelfordLeakStore(InMemoryStateStore):
    """Mutant: one store for every account, and each new account starts with the previous
    account's Welford count, mean and M2. A real cross-account leak."""

    def __init__(self) -> None:
        super().__init__()
        self._previous: str | None = None

    def put_profile(self, profile) -> None:
        super().put_profile(profile)
        if self._previous is not None:
            old = self._state[self._previous]
            self._state[profile.account_id] = _Mutable(n=old.n, mean=old.mean, m2=old.m2)
        self._previous = profile.account_id


def test_parity_comparison_catches_a_cross_account_leak(parity):
    """A shared store alone is not a leak (state is keyed by account), so the mutant carries
    Welford state across; the comparison above must see it."""
    _, merged, _, _, _ = parity
    shared = WelfordLeakStore()
    leaked = score_accounts(PARITY, keep_txn_ids=True, new_store=lambda: shared)
    _, order = sorted_by_key(leaked)
    assert not np.array_equal(leaked.features[order], np.array([r[1] for r in merged]))


def test_growing_the_arrays_loses_and_duplicates_nothing(parity):
    """Capacity 16 forces about eight doublings on 2,201 rows."""
    scored = parity[2]
    grown = score_accounts(PARITY, keep_txn_ids=True, initial_capacity=16)
    assert len(grown) == len(scored)
    assert grown.txn_ids == scored.txn_ids
    for name in ("features", "time_ms", "account", "rule_flag", "rule_codes", "scenario"):
        assert np.array_equal(getattr(grown, name), getattr(scored, name)), name
    assert grown.instances == scored.instances


def test_growing_a_full_array_keeps_its_last_row():
    """Growth when every slot is in use: the last row before the copy must survive it."""
    cols = _Columns(4)
    for row in range(4):
        cols.features[row] = row
        cols.time_ms[row] = row
        cols.account[row] = row
        cols.rule_flag[row] = True
        cols.rule_codes[row] = row
        cols.scenario[row] = row
    cols.n = 4
    cols.reserve(1)
    assert len(cols.time_ms) == 8
    assert cols.time_ms[:4].tolist() == [0, 1, 2, 3]
    assert cols.features[:4, 0].tolist() == [0.0, 1.0, 2.0, 3.0]
    assert cols.account[:4].tolist() == [0, 1, 2, 3]
    assert cols.rule_flag[:4].all()
    assert cols.rule_codes[:4].tolist() == [0, 1, 2, 3]
    assert cols.scenario[:4].tolist() == [0, 1, 2, 3]


def test_rule_bits_follow_the_order_of_rules_v1(parity):
    """Pins the bit mapping. A reordered RULES or a rules-v2 fails here until the mapping and
    RULES_VERSION are updated together."""
    assert RULES_VERSION == "rules-v1"
    assert RULE_CODES == ("R001", "R002", "R003", "R004", "R005", "R006", "R007", "R008")
    scored = parity[2]
    assert scored.rules_version == RULES_VERSION
    assert scored.rule_code_order == RULE_CODES
    assert np.array_equal(scored.rule_flag, scored.rule_codes != 0)


# --- Split assignment (ADR-013 D3) ---


def test_split_boundaries_belong_to_the_later_split():
    validation, test = SMALL_PLAN.starts(SMALL)
    v, t = to_ms(validation), to_ms(test)
    times = np.array([to_ms(SMALL.start), v - 1, v, t - 1, t], dtype=np.int64)
    assert SMALL_PLAN.assign(times, SMALL).tolist() == [0, 0, 1, 1, 2]


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        ("2026-02-03T23:59:59.999+00:00", Split.TRAIN),
        ("2026-02-04T00:00:00.000+00:00", Split.VALIDATION),
        ("2026-02-13T23:59:59.999+00:00", Split.VALIDATION),
        ("2026-02-14T00:00:00.000+00:00", Split.TEST),
    ],
)
def test_adr013_boundary_events_land_in_the_later_split(moment, expected):
    config = GeneratorConfig(n_accounts=1, days=60)
    time_ms = np.array([to_ms(datetime.fromisoformat(moment))], dtype=np.int64)
    assert SplitPlan().assign(time_ms, config).tolist() == [expected]


def test_adr013_plan_dates():
    config = GeneratorConfig(n_accounts=1, days=60)
    assert config.start.isoformat() == "2026-01-05T00:00:00+00:00"
    assert SplitPlan().dates(config) == {
        "train_start": "2026-01-05T00:00:00+00:00",
        "validation_start": "2026-02-04T00:00:00+00:00",
        "test_start": "2026-02-14T00:00:00+00:00",
        "test_end": "2026-03-06T00:00:00+00:00",
    }


def test_split_plan_must_leave_test_days():
    with pytest.raises(ValueError, match="no test days"):
        SplitPlan(train_days=14, validation_days=6).starts(SMALL)
    with pytest.raises(ValueError, match="at least one day"):
        SplitPlan(train_days=0, validation_days=4).starts(SMALL)


# --- The model (ADR-013 D5) ---


@pytest.fixture(scope="module")
def small():
    scored = score_accounts(SMALL)
    split = SMALL_PLAN.assign(scored.time_ms, SMALL)
    train = split == Split.TRAIN
    model = fit_isolation_forest(scored.features, train, SMALL.seed)
    scores = anomaly_scores(model, scored.features)
    return scored, split, model, scores


def test_training_matrix_holds_only_warm_train_rows(small):
    scored, split, _, _ = small
    train = split == Split.TRAIN
    cold_train = train & ~warm_rows(scored.features)
    assert cold_train.sum() >= SMALL.n_accounts  # the filter has rows to remove
    matrix = training_matrix(scored.features, train)
    assert matrix.dtype == np.float32
    assert len(matrix) == (train & warm_rows(scored.features)).sum()
    assert matrix[:, HISTORY_N].min() >= MIN_HISTORY_FOR_ZSCORE


def test_threshold_is_computed_from_validation_rows_only(small):
    """The review's watch item 2. Poison every train and test score with NaN: if any of them reached
    the threshold, choose_threshold would refuse it."""
    _, split, _, scores = small
    poisoned = scores.copy()
    poisoned[split != Split.VALIDATION] = np.nan
    threshold = freeze_threshold(poisoned, split)
    assert threshold == freeze_threshold(scores, split)
    assert threshold == choose_threshold(scores[split == Split.VALIDATION])


def test_choose_threshold_refuses_non_finite_or_empty_scores():
    with pytest.raises(ValueError, match="finite"):
        choose_threshold(np.array([0.1, np.nan, 0.3]))
    with pytest.raises(ValueError, match="no validation"):
        choose_threshold(np.array([]))


def test_threshold_sets_a_one_and_a_half_percent_validation_alert_rate(small):
    _, split, _, scores = small
    validation = scores[split == Split.VALIDATION]
    rate = model_alerts(validation, freeze_threshold(scores, split)).mean()
    assert 1 - THRESHOLD_QUANTILE <= rate <= 1 - THRESHOLD_QUANTILE + 2 / len(validation)


def test_threshold_is_an_observed_validation_score(small):
    """method="higher" takes a real score at the 98.5th percentile, never an interpolation."""
    _, split, _, scores = small
    validation = np.sort(scores[split == Split.VALIDATION])
    position = int(np.ceil(THRESHOLD_QUANTILE * (len(validation) - 1)))
    assert freeze_threshold(scores, split) == validation[position]


def test_a_score_at_the_threshold_alerts_and_the_next_float_below_does_not():
    threshold = 0.573152593859
    below = np.nextafter(threshold, -np.inf)
    assert model_alerts(np.array([threshold, below]), threshold).tolist() == [True, False]


def test_fit_is_deterministic_for_a_seed(small):
    scored, split, _, scores = small
    again = fit_isolation_forest(scored.features, split == Split.TRAIN, SMALL.seed)
    again_scores = anomaly_scores(again, scored.features)
    assert np.array_equal(again_scores, scores)
    assert freeze_threshold(again_scores, split) == freeze_threshold(scores, split)


# --- Saving and loading (ADR-013 D5, the review's watch item 3) ---


@pytest.fixture
def saved(small, tmp_path):
    _, split, model, scores = small
    card = save_model(
        model,
        tmp_path,
        threshold=freeze_threshold(scores, split),
        seed=SMALL.seed,
        split_dates=SMALL_PLAN.dates(SMALL),
    )
    return tmp_path, card


def test_save_and_load_round_trip(small, saved):
    scored, _, _, scores = small
    directory, card = saved
    loaded, loaded_card = load_model(directory)
    assert loaded_card == card
    assert np.array_equal(anomaly_scores(loaded, scored.features), scores)


def edit_card(directory, **changes):
    path = directory / scorer.CARD_FILE
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.update(changes)
    path.write_text(json.dumps(raw), encoding="utf-8")


@pytest.fixture
def no_unpickling(monkeypatch):
    import joblib

    def refuse(*_args, **_kwargs):
        raise AssertionError("joblib.load was reached")

    monkeypatch.setattr(joblib, "load", refuse)


def test_loader_refuses_a_changed_model_file_before_unpickling(saved, no_unpickling):
    directory, _ = saved
    with (directory / scorer.MODEL_FILE).open("ab") as handle:
        handle.write(b"\0")
    with pytest.raises(ModelIntegrityError, match="SHA-256"):
        load_model(directory)


def test_loader_refuses_another_feature_schema(saved, no_unpickling):
    directory, _ = saved
    edit_card(directory, feature_schema_hash="0" * 16)
    with pytest.raises(ModelIntegrityError, match="feature schema"):
        load_model(directory)


@pytest.mark.parametrize("field", ["sklearn_version", "numpy_version"])
def test_loader_refuses_other_library_versions(saved, no_unpickling, field):
    directory, _ = saved
    edit_card(directory, **{field: "0.0.0"})
    with pytest.raises(ModelIntegrityError, match="running"):
        load_model(directory)


def test_loader_refuses_a_card_with_missing_or_extra_fields(saved, no_unpickling):
    directory, _ = saved
    edit_card(directory, note="extra")
    with pytest.raises(ModelIntegrityError, match="fields differ"):
        load_model(directory)
