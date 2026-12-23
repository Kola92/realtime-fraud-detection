"""Normal (non-fraud) traffic. Fraud scenarios are injected separately (RULES_AND_SCENARIOS)."""

import heapq
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from datetime import time as clock_time
from uuid import UUID
from zoneinfo import ZoneInfo

import numpy as np

from fraudsvc.core.fx import FX_TO_NGN
from fraudsvc.core.models import MAX_AMOUNT_MINOR, Channel, Currency, Geo, TransactionEvent
from fraudsvc.producer.population import GeneratorConfig, HiddenProfile, zipf_cumulative

CHANNELS = tuple(Channel)  # card_present, card_online, transfer, ussd
CHANNEL_AMOUNT_MULTIPLIER = np.array([1.0, 1.2, 3.0, 0.3])
CHANNEL_POOL = (0, 0, 1, 2)  # 0 card merchants, 1 payees, 2 utilities
USD_SHARE_OF_CARD_ONLINE = 0.03
WEEKDAY_FACTOR = np.array([1.0, 1.0, 1.0, 1.0, 1.1, 1.2, 0.9])  # Monday to Sunday
JITTER_SD_DEG = 0.03  # roughly 3 km of scatter around the home city centre
JITTER_MAX_DEG = 0.1
MIN_AMOUNT_MINOR = 100  # at least 1.00 of any currency


def _pool_indices(u: np.ndarray, channel_idx: np.ndarray, hp: HiddenProfile) -> np.ndarray:
    """Pick a merchant index per event, Zipf-weighted within the channel's pool."""
    pools = (hp.card_merchants, hp.payees, hp.utilities)
    out = np.zeros(len(channel_idx), dtype=np.int64)
    for pool_id, pool in enumerate(pools):
        channels_for_pool = [c for c, p in enumerate(CHANNEL_POOL) if p == pool_id]
        mask = np.isin(channel_idx, channels_for_pool)
        if mask.any():
            idx = np.searchsorted(zipf_cumulative(len(pool)), u[mask], side="right")
            out[mask] = np.minimum(idx, len(pool) - 1)
    return out


def generate_account_events(hp: HiddenProfile, config: GeneratorConfig) -> list[TransactionEvent]:
    """All normal events for one account, sorted by time. Depends only on the account's seed."""
    rng = np.random.default_rng(hp.traffic_seed)
    tz = ZoneInfo(hp.profile.home_tz)
    first_day = config.start.date()

    day_offsets = np.arange(config.days)
    weekdays = (config.start.weekday() + day_offsets) % 7
    counts = rng.poisson(hp.txns_per_day * WEEKDAY_FACTOR[weekdays])
    n = int(counts.sum())
    if n == 0:
        return []

    day_idx = np.repeat(day_offsets, counts)
    hours = rng.choice(24, size=n, p=hp.hour_weights)
    minutes = rng.integers(0, 60, size=n)
    seconds = rng.integers(0, 60, size=n)
    channel_idx = rng.choice(len(CHANNELS), size=n, p=hp.channel_weights)
    z = rng.standard_normal(n)
    usd_roll = rng.random(n)
    merchant_u = rng.random(n)
    ip_idx = rng.integers(0, len(hp.ip_pool), size=n)
    device_u = rng.random(n)
    jitter = np.clip(rng.normal(0.0, JITTER_SD_DEG, size=(n, 2)), -JITTER_MAX_DEG, JITTER_MAX_DEG)
    uuid_bytes = rng.bytes(16 * n)

    ngn = (
        hp.median_amount_ngn * CHANNEL_AMOUNT_MULTIPLIER[channel_idx] * np.exp(hp.amount_sigma * z)
    )
    ngn_minor = np.clip(np.rint(ngn * 100), MIN_AMOUNT_MINOR, MAX_AMOUNT_MINOR)
    usd_minor = np.clip(
        np.rint(ngn / FX_TO_NGN[Currency.USD] * 100), MIN_AMOUNT_MINOR, MAX_AMOUNT_MINOR
    )
    use_usd = (channel_idx == CHANNELS.index(Channel.CARD_ONLINE)) & (
        usd_roll < USD_SHARE_OF_CARD_ONLINE
    )
    pool_idx = _pool_indices(merchant_u, channel_idx, hp)

    pools = (hp.card_merchants, hp.payees, hp.utilities)
    p = hp.profile
    events: list[TransactionEvent] = []
    for k in range(n):
        channel = CHANNELS[int(channel_idx[k])]
        merchant = pools[CHANNEL_POOL[int(channel_idx[k])]][int(pool_idx[k])]
        online = channel in (Channel.CARD_ONLINE, Channel.TRANSFER)
        local_dt = datetime.combine(
            first_day + timedelta(days=int(day_idx[k])),
            clock_time(int(hours[k]), int(minutes[k]), int(seconds[k])),
            tzinfo=tz,
        )
        if use_usd[k]:
            currency, amount = Currency.USD, int(usd_minor[k])
        else:
            currency, amount = Currency.NGN, int(ngn_minor[k])
        device = hp.devices[0] if len(hp.devices) == 1 or device_u[k] < 0.85 else hp.devices[1]
        events.append(
            TransactionEvent(
                txn_id=UUID(bytes=uuid_bytes[16 * k : 16 * (k + 1)], version=4),
                occurred_at=local_dt.astimezone(UTC),
                account_id=p.account_id,
                amount_minor=amount,
                currency=currency,
                merchant_id=merchant.merchant_id,
                merchant_category=merchant.mcc,
                channel=channel,
                ip=hp.ip_pool[int(ip_idx[k])] if online else None,
                geo=Geo(
                    country=p.home_country,
                    city=p.home_city,
                    lat=float(np.clip(p.home_lat + jitter[k, 0], -90, 90)),
                    lon=float(np.clip(p.home_lon + jitter[k, 1], -180, 180)),
                ),
                device_id=device if online else None,
            )
        )
    events.sort(key=lambda e: e.occurred_at)
    return events


def iter_normal_transactions(
    population: tuple[HiddenProfile, ...], config: GeneratorConfig
) -> Iterator[TransactionEvent]:
    """All accounts' events merged into one stream ordered by event time."""
    streams = [generate_account_events(hp, config) for hp in population]
    return heapq.merge(*streams, key=lambda e: e.occurred_at)
