"""Hidden account behaviour profiles and the seeded population builder (ADR-002).

A HiddenProfile holds what only the generator knows (typical amounts, usual devices,
usual merchants). Only its bank-visible AccountProfile is ever shown to the scorer.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache

import numpy as np

from fraudsvc.core.geo import HOME_CITY_WEIGHTS, NIGERIAN_CITIES
from fraudsvc.core.models import AccountProfile

MAX_ACCOUNTS = 1_000_000  # account ids carry six digits


@dataclass(frozen=True)
class Merchant:
    merchant_id: str
    mcc: str


# Grocery, restaurants, fuel, department store, misc retail, taxi, pharmacy, electronics.
CARD_MCCS = ("5411", "5812", "5541", "5311", "5999", "4121", "5912", "5732")
CARD_MERCHANTS = tuple(Merchant(f"mch_{m}_{i:03d}", m) for m in CARD_MCCS for i in range(40))
PAYEES = tuple(Merchant(f"pay_{i:05d}", "4829") for i in range(3000))  # money transfer
UTILITIES = tuple(Merchant(f"util_{m}_{i:02d}", m) for m in ("4814", "4900") for i in range(10))

# RFC 5737 documentation ranges: IPv4-looking addresses that point at no real network.
DOC_IPS = tuple(
    f"{prefix}.{host}"
    for prefix in ("192.0.2", "198.51.100", "203.0.113")
    for host in range(1, 255)
)

# Relative activity by local hour (0 to 23): quiet nights, midday and evening peaks.
BASE_HOUR_WEIGHTS = np.array(
    [0.2, 0.1, 0.1, 0.1, 0.2, 0.5, 1.5, 3.0, 4.0, 4.5, 5.0, 5.5,
     6.0, 5.5, 5.0, 5.0, 5.5, 6.0, 6.5, 6.0, 5.0, 3.5, 2.0, 1.0]
)  # fmt: skip

# Per-account channel mix (Dirichlet). Order follows Channel: card_present, card_online,
# transfer, ussd. Mean mix is 35, 25, 25, 15 percent.
CHANNEL_ALPHA = (7.0, 5.0, 5.0, 3.0)


@dataclass(frozen=True)
class GeneratorConfig:
    n_accounts: int = 2000
    seed: int = 42
    start: datetime = datetime(2026, 1, 5, tzinfo=UTC)  # a Monday
    days: int = 60

    def __post_init__(self) -> None:
        if not 0 < self.n_accounts <= MAX_ACCOUNTS:
            raise ValueError(f"n_accounts must be between 1 and {MAX_ACCOUNTS}")
        if self.days <= 0:
            raise ValueError("days must be positive")
        if self.start.tzinfo is None:
            raise ValueError("start must be timezone-aware")


@dataclass(frozen=True, eq=False)
class HiddenProfile:
    profile: AccountProfile
    median_amount_ngn: float
    amount_sigma: float
    txns_per_day: float
    hour_weights: np.ndarray
    channel_weights: np.ndarray
    devices: tuple[str, ...]
    ip_pool: tuple[str, ...]
    card_merchants: tuple[Merchant, ...]
    payees: tuple[Merchant, ...]
    utilities: tuple[Merchant, ...]
    traffic_seed: np.random.SeedSequence


@cache
def zipf_cumulative(n: int) -> np.ndarray:
    """Cumulative Zipf weights (1/rank) over n items: people favour a few usual merchants."""
    weights = 1.0 / np.arange(1, n + 1)
    cumulative = np.cumsum(weights / weights.sum())
    cumulative.flags.writeable = False
    return cumulative


def _pick(rng: np.random.Generator, pool: tuple[Merchant, ...], k: int) -> tuple[Merchant, ...]:
    idx = rng.choice(len(pool), size=k, replace=False)
    return tuple(pool[i] for i in idx.tolist())


def _make_hidden_profile(
    index: int, seed: np.random.SeedSequence, config: GeneratorConfig
) -> HiddenProfile:
    profile_seed, traffic_seed = seed.spawn(2)  # independent streams
    rng = np.random.default_rng(profile_seed)

    city = NIGERIAN_CITIES[int(rng.choice(len(NIGERIAN_CITIES), p=HOME_CITY_WEIGHTS))]
    age_days = int(rng.integers(30, 1800))
    profile = AccountProfile(
        account_id=f"acc_{index:06d}",
        created_at=config.start - timedelta(days=age_days),
        home_country=city.country,
        home_city=city.name,
        home_lat=city.lat,
        home_lon=city.lon,
        home_tz=city.tz,
    )

    shift = int(rng.integers(-2, 3))  # early birds and night owls
    hour_weights = np.roll(BASE_HOUR_WEIGHTS, shift)
    n_devices = 2 if rng.random() < 0.3 else 1
    devices = tuple(f"dev_{int(rng.integers(0, 16**8)):08x}" for _ in range(n_devices))
    ip_idx = rng.choice(len(DOC_IPS), size=3, replace=False)

    return HiddenProfile(
        profile=profile,
        median_amount_ngn=float(rng.lognormal(mean=np.log(8_000), sigma=0.8)),
        amount_sigma=float(rng.uniform(0.5, 0.9)),
        txns_per_day=float(np.clip(rng.lognormal(mean=np.log(2.0), sigma=0.5), 0.3, 12.0)),
        hour_weights=hour_weights / hour_weights.sum(),
        channel_weights=rng.dirichlet(CHANNEL_ALPHA),
        devices=devices,
        ip_pool=tuple(DOC_IPS[i] for i in ip_idx.tolist()),
        card_merchants=_pick(rng, CARD_MERCHANTS, 12),
        payees=_pick(rng, PAYEES, 8),
        utilities=_pick(rng, UTILITIES, 4),
        traffic_seed=traffic_seed,
    )


def build_population(config: GeneratorConfig) -> tuple[HiddenProfile, ...]:
    """Deterministic: account i depends only on (seed, i), not on n_accounts."""
    seeds = np.random.SeedSequence(config.seed).spawn(config.n_accounts)
    return tuple(_make_hidden_profile(i, ss, config) for i, ss in enumerate(seeds))
