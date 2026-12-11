from math import isfinite

from fraudsvc.core.features import FEATURE_NAMES, FeatureExtractor
from fraudsvc.core.state import InMemoryStateStore
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.traffic import iter_normal_transactions

CFG = GeneratorConfig(n_accounts=40, days=14, seed=11)


def run_pipeline():
    population = build_population(CFG)
    store = InMemoryStateStore()
    for hp in population:
        store.put_profile(hp.profile)
    extractor = FeatureExtractor(store)
    return [
        (e.txn_id, extractor.process(e)) for e in iter_normal_transactions(population, CFG)
    ]


def test_every_vector_is_complete_and_finite():
    rows = run_pipeline()
    assert rows
    for _, vec in rows:
        assert len(vec) == len(FEATURE_NAMES)
        assert all(isfinite(x) for x in vec)


def test_pipeline_is_deterministic_end_to_end():
    assert run_pipeline() == run_pipeline()
