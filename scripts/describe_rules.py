"""Run the full rule engine over normal traffic and report how often each rule fires and how
often an event is flagged. On normal traffic this is the false-positive floor: every flag here is
a false alarm, because nothing fraudulent has been injected yet."""

from collections import Counter

from fraudsvc.core.features import FeatureExtractor
from fraudsvc.core.rules import RULES_VERSION, evaluate_rules
from fraudsvc.core.state import InMemoryStateStore
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.traffic import iter_normal_transactions


def main() -> None:
    cfg = GeneratorConfig(n_accounts=2000, days=60)
    population = build_population(cfg)
    profiles = {hp.profile.account_id: hp.profile for hp in population}
    store = InMemoryStateStore()
    for profile in profiles.values():
        store.put_profile(profile)
    extractor = FeatureExtractor(store)

    per_rule: Counter[str] = Counter()
    flagged = 0
    total = 0
    for event in iter_normal_transactions(population, cfg):
        verdict = evaluate_rules(event, profiles[event.account_id], extractor.process(event))
        total += 1
        flagged += verdict.flagged
        per_rule.update(h.code for h in verdict.hits)

    print(f"rules_version={RULES_VERSION} events={total}")
    print("\nrule hits on NORMAL traffic:")
    for code in sorted(per_rule):
        print(f"  {code}  {per_rule[code]:6d}  {100 * per_rule[code] / total:7.4f}%")
    if not per_rule:
        print("  none")
    print(f"\nflagged (any HIGH): {flagged} = {100 * flagged / total:.4f}% of events")


if __name__ == "__main__":
    main()
