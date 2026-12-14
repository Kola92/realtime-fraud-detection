"""Run the rule engine over normal traffic with fraud scenarios and legitimate twins injected,
and report what the rules catch and what they wrongly flag (ADR-012 D5).

Labels are read from the truth store only after every event has been scored, the same way the
offline evaluation will work: the scorer path never sees them.
"""

from collections import Counter, defaultdict
from datetime import timedelta

from fraudsvc.core.features import FeatureExtractor
from fraudsvc.core.rules import RULES_VERSION, Severity, evaluate_rules
from fraudsvc.core.state import InMemoryStateStore
from fraudsvc.producer.injection import inject
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.scenarios import SCENARIOS_VERSION
from fraudsvc.producer.truth import FRAUD_SCENARIOS, TWIN_OF, Scenario

ECHO_WINDOW = timedelta(hours=24)
TRAVEL_RULES = ("R002", "R007", "R008")


def countries(instance) -> int:
    """Foreign countries an instance visits: 1 for a one-country trip, 3 for a two-country trip
    with its connecting airport."""
    return len({e.geo.country for e in instance.events})


def pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:6.2f}%" if whole else "     -"


def main() -> None:
    cfg = GeneratorConfig(n_accounts=2000, days=60)
    population = build_population(cfg)
    traffic = inject(population, cfg)
    truth = traffic.truth
    profiles = {hp.profile.account_id: hp.profile for hp in population}
    store = InMemoryStateStore()
    for profile in profiles.values():
        store.put_profile(profile)
    extractor = FeatureExtractor(store)

    flagged: dict = {}  # txn_id -> bool (any HIGH)
    hits: dict = {}  # txn_id -> tuple of rule codes, all severities
    high_codes: dict = {}  # txn_id -> tuple of HIGH rule codes
    for event in traffic.events:
        verdict = evaluate_rules(event, profiles[event.account_id], extractor.process(event))
        flagged[event.txn_id] = verdict.flagged
        hits[event.txn_id] = tuple(h.code for h in verdict.hits)
        high_codes[event.txn_id] = tuple(
            h.code for h in verdict.hits if h.severity is Severity.HIGH
        )

    # ---- overview
    total = len(traffic.events)
    n_fraud = sum(1 for r in truth.values() if r.is_fraud)
    n_twin = len(truth) - n_fraud
    print(f"{RULES_VERSION}  {SCENARIOS_VERSION}  seed={cfg.seed}")
    print(f"events={total}  normal={total - len(truth)}  fraud={n_fraud}  twin={n_twin}")
    print(f"fraud rate: {pct(n_fraud, total).strip()} of events")
    print(f"normal events suppressed while travelling: {traffic.suppressed_normal}")
    demoted = ", ".join(f"{s.value} {n}" for s, n in traffic.demoted.items()) or "none"
    print(f"demoted to clean (window did not fit): {demoted}")

    by_account = defaultdict(list)
    for event in traffic.events:
        by_account[event.account_id].append(event)
    instances = traffic.instances
    touched = set(instances)
    fraud_accounts = {a for a, i in instances.items() if i.scenario in FRAUD_SCENARIOS}
    print(
        f"accounts: {cfg.n_accounts}  fraud {len(fraud_accounts)}  "
        f"twin {len(touched) - len(fraud_accounts)}  clean {cfg.n_accounts - len(touched)}"
    )

    third = timedelta(days=cfg.days) / 3
    spread: Counter[int] = Counter(
        min(int((i.start - cfg.start) / third), 2) for i in instances.values()
    )
    print(
        "instance starts by third of the period: "
        + "  ".join(f"{k + 1}: {spread[k]}" for k in range(3))
    )

    # ---- fraud recall
    print("\nFRAUD: rule recall (flagged = any HIGH hit)")
    print(f"  {'scenario':18s} {'inst':>5s} {'events':>6s} {'per-event':>9s} {'per-inst':>9s}  "
          "HIGH rules on fraud events")  # fmt: skip
    for scenario in FRAUD_SCENARIOS:
        group = [i for i in instances.values() if i.scenario is scenario]
        events = [e for i in group for e in i.events]
        caught_events = sum(flagged[e.txn_id] for e in events)
        caught_inst = sum(any(flagged[e.txn_id] for e in i.events) for i in group)
        rules = Counter(c for e in events for c in high_codes[e.txn_id])
        rule_text = " ".join(f"{c}:{n}" for c, n in sorted(rules.items())) or "-"
        print(
            f"  {scenario.value:18s} {len(group):5d} {len(events):6d} "
            f"{pct(caught_events, len(events)):>9s} {pct(caught_inst, len(group)):>9s}  {rule_text}"
        )

    # ---- twin false positives
    print("\nTWINS: false positives on legitimate look-alikes")
    print(f"  {'scenario':18s} {'twin of':18s} {'inst':>5s} {'events':>6s} {'per-event':>9s} "
          f"{'per-inst':>9s}  all rule hits on twin events")  # fmt: skip
    for scenario in (s for s in Scenario if s in TWIN_OF):
        group = [i for i in instances.values() if i.scenario is scenario]
        events = [e for i in group for e in i.events]
        fp_events = sum(flagged[e.txn_id] for e in events)
        fp_inst = sum(any(flagged[e.txn_id] for e in i.events) for i in group)
        rules = Counter(c for e in events for c in hits[e.txn_id])
        rule_text = " ".join(f"{c}:{n}" for c, n in sorted(rules.items())) or "-"
        print(
            f"  {scenario.value:18s} {TWIN_OF[scenario].value:18s} {len(group):5d} "
            f"{len(events):6d} {pct(fp_events, len(events)):>9s} "
            f"{pct(fp_inst, len(group)):>9s}  {rule_text}"
        )

    # ---- the lower-severity travel rules on travel twins. Neither R007 nor R008 is HIGH, so
    # neither flags an event alone, but each is a false alarm an analyst would see (ADR-012 D4).
    print("\nTRAVEL RULES: R002, R007 and R008 hits on legitimate trips (any severity)")
    print(f"  {'trip':29s} {'inst':>4s} {'events':>6s}  "
          + "  ".join(f"{c + ' events / instances':>34s}" for c in TRAVEL_RULES))  # fmt: skip
    travelers = [i for i in instances.values() if i.scenario is Scenario.LEGIT_TRAVELER]
    trips = {
        "legit_traveler, one country": [i for i in travelers if countries(i) == 1],
        "legit_traveler, connecting": [i for i in travelers if countries(i) > 1],
        "legit_traveler, all": travelers,
        "long_haul_travel": [
            i for i in instances.values() if i.scenario is Scenario.LONG_HAUL_TRAVEL
        ],
    }
    for name, group in trips.items():
        events = [e for i in group for e in i.events]
        cells = []
        for code in TRAVEL_RULES:
            per_event = sum(code in hits[e.txn_id] for e in events)
            per_inst = sum(any(code in hits[e.txn_id] for e in i.events) for i in group)
            cells.append(f"{per_event:4d} {pct(per_event, len(events))} / "
                         f"{per_inst:3d} {pct(per_inst, len(group))}")  # fmt: skip
        print(f"  {name:29s} {len(group):4d} {len(events):6d}  " + "  ".join(cells))

    # ---- echo: genuine events flagged within 24 h after the fraud group ends
    print("\nECHO: genuine events flagged within 24h after the account's fraud ends")
    print(f"  {'scenario':18s} {'events':>7s} {'flagged':>7s} {'rate':>8s} {'inst hit':>8s}  rules")
    echo_ids: set = set()
    for scenario in FRAUD_SCENARIOS:
        n_events = n_flagged = inst_hit = 0
        rules: Counter[str] = Counter()
        for account, instance in instances.items():
            if instance.scenario is not scenario:
                continue
            end = instance.events[-1].occurred_at
            window = [
                e
                for e in by_account[account]
                if end < e.occurred_at <= end + ECHO_WINDOW and e.txn_id not in truth
            ]
            hit = [e for e in window if flagged[e.txn_id]]
            echo_ids.update(e.txn_id for e in window)
            n_events += len(window)
            n_flagged += len(hit)
            inst_hit += bool(hit)
            rules.update(c for e in hit for c in high_codes[e.txn_id])
        rule_text = " ".join(f"{c}:{n}" for c, n in sorted(rules.items())) or "-"
        print(
            f"  {scenario.value:18s} {n_events:7d} {n_flagged:7d} {pct(n_flagged, n_events):>8s} "
            f"{inst_hit:8d}  {rule_text}"
        )

    # ---- organic and residual false positives on normal traffic
    def normal_fp(accounts: set[str], exclude: set) -> tuple[int, int, Counter[str]]:
        n = f = 0
        rules: Counter[str] = Counter()
        for account in accounts:
            for e in by_account[account]:
                if e.txn_id in truth or e.txn_id in exclude:
                    continue
                n += 1
                if flagged[e.txn_id]:
                    f += 1
                    rules.update(high_codes[e.txn_id])
        return n, f, rules

    clean = set(by_account) - touched
    n, f, rules = normal_fp(clean, set())
    rule_text = " ".join(f"{c}:{k}" for c, k in sorted(rules.items())) or "-"
    print(f"\nORGANIC: clean accounts {f}/{n} = {pct(f, n).strip()} flagged  ({rule_text})")
    n, f, rules = normal_fp(touched, echo_ids)
    rule_text = " ".join(f"{c}:{k}" for c, k in sorted(rules.items())) or "-"
    print(
        f"RESIDUAL: other normal events on touched accounts {f}/{n} = "
        f"{pct(f, n).strip()} flagged  ({rule_text})"
    )


if __name__ == "__main__":
    main()
