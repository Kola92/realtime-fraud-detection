"""Print summary statistics of generated normal traffic, to eyeball whether it is believable."""

import statistics
from collections import Counter
from zoneinfo import ZoneInfo

from fraudsvc.core.fx import to_ngn_minor
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.traffic import iter_normal_transactions


def main() -> None:
    cfg = GeneratorConfig(n_accounts=2000, days=60)
    population = build_population(cfg)
    events = list(iter_normal_transactions(population, cfg))
    n = len(events)
    print(f"accounts={cfg.n_accounts} days={cfg.days} events={n}")
    print(f"avg per account per day: {n / cfg.n_accounts / cfg.days:.2f}")

    print("\nchannel mix (%):")
    for k, v in Counter(e.channel.value for e in events).most_common():
        print(f"  {k:12s} {100 * v / n:5.1f}")

    print("\ncurrency mix (%):")
    for k, v in Counter(e.currency.value for e in events).most_common():
        print(f"  {k:4s} {100 * v / n:5.1f}")

    ngn = sorted(to_ngn_minor(e.amount_minor, e.currency) / 100 for e in events)

    def q(p: float) -> float:
        return ngn[int(p * (n - 1))]

    print("\namount in NGN (all channels):")
    print(
        f"  p05={q(0.05):,.0f} median={q(0.5):,.0f} p95={q(0.95):,.0f} "
        f"p99={q(0.99):,.0f} max={ngn[-1]:,.0f}"
    )

    tz = ZoneInfo("Africa/Lagos")
    hours = Counter(e.occurred_at.astimezone(tz).hour for e in events)
    print("\nshare of events by local hour (%):")
    print("  " + " ".join(f"{h:02d}:{100 * hours[h] / n:4.1f}" for h in range(24)))

    per_acct = Counter(e.account_id for e in events)
    counts = sorted(per_acct.values())
    print(
        f"\nevents per account: min={counts[0]} "
        f"median={statistics.median(counts):.0f} max={counts[-1]}"
    )
    print(f"accounts with zero events: {cfg.n_accounts - len(per_acct)}")

    merchants = Counter(e.merchant_id for e in events)
    top = merchants.most_common(1)[0]
    print(f"distinct merchants used: {len(merchants)}; busiest: {top[0]} ({top[1]} events)")


if __name__ == "__main__":
    main()
