"""Run normal traffic through the feature pipeline and print how the features and the draft
rule thresholds behave. Normal traffic should rarely trip HIGH rules: this is the false-positive
baseline that the rule thresholds in docs/RULES_AND_SCENARIOS.md are judged against."""

from collections import defaultdict

import numpy as np

from fraudsvc.core.features import FEATURE_NAMES, FeatureExtractor
from fraudsvc.core.state import InMemoryStateStore
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.traffic import iter_normal_transactions


def main() -> None:
    cfg = GeneratorConfig(n_accounts=2000, days=60)
    population = build_population(cfg)
    store = InMemoryStateStore()
    for hp in population:
        store.put_profile(hp.profile)
    extractor = FeatureExtractor(store)

    rows = []
    channels = []
    for event in iter_normal_transactions(population, cfg):
        rows.append(extractor.process(event))
        channels.append(event.channel.value)
    x = np.array(rows)
    ch = np.array(channels)
    n = len(x)
    col = {name: x[:, i] for i, name in enumerate(FEATURE_NAMES)}
    print(f"events={n} features={x.shape[1]} any_nan={bool(np.isnan(x).any())}")

    print("\nfeature summary (mean, p50, p99, max):")
    for name in FEATURE_NAMES:
        v = col[name]
        print(
            f"  {name:24s} {v.mean():9.3f} {np.median(v):9.3f} {np.quantile(v, 0.99):9.3f} {v.max():9.3f}"
        )

    warm = col["history_n"] >= 10
    print(f"\nrows with history_n >= 10: {100 * warm.mean():.1f}%")
    print("draft rule conditions on NORMAL traffic (percent of all events):")
    print(f"  R001 count_1h >= 6                      {100 * (col['count_1h'] >= 6).mean():6.3f}")
    print(
        f"  R002 geo velocity > 900 km/h            {100 * (np.expm1(col['log_geo_velocity_kmh']) > 900).mean():6.3f}"
    )
    small = np.expm1(col["log_amount"]) <= 500_000
    online = ch == "card_online"
    print(
        f"  R003 count_1h >= 4, small, card_online  {100 * ((col['count_1h'] >= 4) & small & online).mean():6.3f}"
    )
    print(
        f"  R005 transfer, zscore >= 4, hist >= 10  {100 * ((ch == 'transfer') & (col['amount_zscore'] >= 4) & warm).mean():6.3f}"
    )
    print(
        f"  R006 new device and zscore >= 2         {100 * ((col['is_new_device'] == 1) & (col['amount_zscore'] >= 2)).mean():6.3f}"
    )

    print("\nz-score tail on warm normal traffic (percent):")
    for t in (2, 2.5, 3, 4):
        print(f"  z >= {t:<3}  {100 * (col['amount_zscore'][warm] >= t).mean():6.3f}")

    by_hist = defaultdict(list)
    for h, nd in zip(col["history_n"], col["is_new_device"], strict=True):
        by_hist["first 5" if h < 5 else "5 to 49" if h < 50 else "50+"].append(nd)
    print("\nis_new_device rate by account history:")
    for k, v in by_hist.items():
        print(f"  {k:8s} {100 * np.mean(v):6.2f}%  (n={len(v)})")


if __name__ == "__main__":
    main()
