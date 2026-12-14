"""Fraud scenarios and their legitimate twins (RULES_AND_SCENARIOS section 2, ADR-012).

Each builder is a pure function of (owner, window, rng) and returns an Instance: the injected
events plus any stretch of the owner's normal traffic that must be suppressed (legitimate travel
replaces home activity, ADR-012 D4). A builder returns None when the instance cannot fit inside
the window; the scheduler then demotes the account to clean and counts it.

Field values come from exactly two places (ADR-012 D3). Owner context: known devices, payees,
merchants, IP pool and home city. Attacker context: a fresh device id in the normal dev_%08x
format, an IP from the same documentation ranges, merchants and payees outside the owner's own.
Nothing about an injected event's format says "fraud"; a detector can only win on behaviour.
"""

from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from math import exp
from uuid import UUID
from zoneinfo import ZoneInfo

import numpy as np

from fraudsvc.core.fx import FX_TO_NGN
from fraudsvc.core.geo import FOREIGN_CITIES, NIGERIAN_CITIES, City, haversine_km
from fraudsvc.core.models import MAX_AMOUNT_MINOR, Channel, Currency, Geo, TransactionEvent
from fraudsvc.producer.population import (
    CARD_MERCHANTS,
    DOC_IPS,
    PAYEES,
    GeneratorConfig,
    HiddenProfile,
    Merchant,
    zipf_cumulative,
)
from fraudsvc.producer.traffic import (
    CHANNEL_AMOUNT_MULTIPLIER,
    CHANNELS,
    JITTER_MAX_DEG,
    JITTER_SD_DEG,
    MIN_AMOUNT_MINOR,
)
from fraudsvc.producer.truth import Scenario

SCENARIOS_VERSION = "scenarios-v2"

# --- scenarios-v2 constants. Changing any of these means a new SCENARIOS_VERSION. ---
# Account takeover: 1 to 3 events, 2.5 to 8 times typical, 20% from a distant Nigerian city.
TAKEOVER_EVENTS = (1, 3)
TAKEOVER_MULTIPLIER = (2.5, 8.0)
TAKEOVER_DOMESTIC_SHARE = 0.20
TAKEOVER_DOMESTIC_MIN_KM = 300.0
TAKEOVER_TRANSFER_SHARE = 0.60
TAKEOVER_GAP_MINUTES = (2.0, 30.0)
# Card testing: 5 to 12 card_online events within 10 minutes, NGN 100 to 2,000, mixed merchants.
CARD_TESTING_EVENTS = (5, 12)
CARD_TESTING_SPAN_S = 10 * 60
CARD_TESTING_NGN = (100, 2_000)
# Impossible travel: one event 20 to 90 minutes after a real owner event, more than 1,000 km away.
IMPOSSIBLE_DELAY_MINUTES = (20.0, 90.0)
IMPOSSIBLE_MIN_KM = 1_000.0
IMPOSSIBLE_CARD_PRESENT_SHARE = 0.70
IMPOSSIBLE_MULTIPLIER = (1.0, 3.0)
# Velocity burst: 8 to 15 events within 30 minutes at ordinary amounts.
VELOCITY_EVENTS = (8, 15)
VELOCITY_SPAN_S = 30 * 60
# Account drain: 1 to 3 transfers at 5 to 15 times typical; half use the owner's own device (APP).
DRAIN_EVENTS = (1, 3)
DRAIN_MULTIPLIER = (5.0, 15.0)
DRAIN_GAP_MINUTES = (5.0, 120.0)
DRAIN_OWNER_DEVICE_SHARE = 0.50
# Legitimate traveler: 2 to 5 days per country, 25% visit two countries.
TRAVELER_DAYS = (2, 5)
TRAVELER_TWO_COUNTRY_SHARE = 0.25
TRAVELER_SETTLE_HOURS = (1.0, 12.0)
# Two-country trips fly out through a connecting airport and buy one thing there, so the home
# country, the connection and the first destination can all fall inside 24 h (D4 correction).
CONNECTION_LAYOVER_HOURS = (0.25, 1.5)  # arrival at the connection to the airport purchase
TRIP_CHANNEL_WEIGHTS = (0.60, 0.30, 0.10)  # card_present, card_online, transfer
# New-device upgrade: 2 to 5 online events on a new device at home over the next 3 days.
UPGRADE_EVENTS = (2, 5)
UPGRADE_FOLLOW_DAYS = 3
# Shopping burst: 3 to 5 card purchases at normal amounts within one hour.
SHOPPING_EVENTS = (3, 5)
SHOPPING_SPAN_S = 3600
SHOPPING_ONLINE_SHARE = 0.60
# Long-haul travel: a city more than 1,000 km away, 1 to 4 days, gap max(6 h, d / 700 + 2 h).
LONG_HAUL_DAYS = (1, 4)
LONG_HAUL_MIN_GAP = timedelta(hours=6)
LONG_HAUL_GAP_STRETCH = (1.0, 1.25)
# Salary day: 4 to 6 bill-payment transfers within an hour.
SALARY_EVENTS = (4, 6)
SALARY_SPAN_S = 3600
# Rent or fees: one transfer to a known payee at 4 to 6 times typical.
RENT_MULTIPLIER = (4.0, 6.0)
# Every flight leg takes at least distance / 700 km/h plus 2 hours at airports (ADR-012 D4).
FLIGHT_KMH = 700.0
FLIGHT_OVERHEAD = timedelta(hours=2)
OWNER_SECOND_DEVICE_SHARE = 0.15  # matches the normal generator's 85/15 device split
# --- end of scenarios-v2 constants ---

ACCRA = next(c for c in FOREIGN_CITIES if c.name == "Accra")
HOME_DEVICE_FMT = "dev_{:08x}"


@dataclass(frozen=True, eq=False)
class OwnerContext:
    """Everything a builder may read about one account: its hidden profile and normal traffic."""

    hp: HiddenProfile
    normal: tuple[TransactionEvent, ...]  # this account's normal events, sorted by time
    config: GeneratorConfig

    @property
    def home(self) -> City:
        p = self.hp.profile
        return City(p.home_city, p.home_country, p.home_lat, p.home_lon, p.home_tz)


@dataclass(frozen=True)
class Window:
    """An instance must start at or after `earliest` and finish strictly before `end`."""

    earliest: datetime
    end: datetime


@dataclass(frozen=True)
class Instance:
    scenario: Scenario
    events: tuple[TransactionEvent, ...]  # sorted by time, at least one
    # Normal events with after < occurred_at <= until are removed (legitimate travel only).
    suppress: tuple[tuple[datetime, datetime], ...] = ()

    @property
    def start(self) -> datetime:
        return self.events[0].occurred_at

    @property
    def last(self) -> datetime:
        times = [self.events[-1].occurred_at, *(until for _, until in self.suppress)]
        return max(times)


Builder = Callable[[OwnerContext, Window, np.random.Generator], Instance | None]


# --------------------------------------------------------------------------- helpers


def _uniform(rng: np.random.Generator, bounds: tuple[float, float]) -> float:
    return float(rng.uniform(bounds[0], bounds[1]))


def _count(rng: np.random.Generator, bounds: tuple[int, int]) -> int:
    return int(rng.integers(bounds[0], bounds[1] + 1))


def _uuid(rng: np.random.Generator) -> UUID:
    return UUID(bytes=rng.bytes(16), version=4)


def _geo(city: City, rng: np.random.Generator) -> Geo:
    """City centre plus the same scatter normal traffic uses around home."""
    jitter = np.clip(rng.normal(0.0, JITTER_SD_DEG, size=2), -JITTER_MAX_DEG, JITTER_MAX_DEG)
    return Geo(
        country=city.country,
        city=city.name,
        lat=float(np.clip(city.lat + jitter[0], -90, 90)),
        lon=float(np.clip(city.lon + jitter[1], -180, 180)),
    )


def _distance_km(a: City, b: City) -> float:
    return haversine_km(a.lat, a.lon, b.lat, b.lon)


def flight_gap(distance_km: float) -> timedelta:
    return timedelta(hours=distance_km / FLIGHT_KMH) + FLIGHT_OVERHEAD


def long_haul_gap(distance_km: float) -> timedelta:
    return max(LONG_HAUL_MIN_GAP, flight_gap(distance_km))


def typical_ngn(hp: HiddenProfile, channel: Channel) -> float:
    """The owner's typical amount on a channel, in NGN (ADR-012 D3)."""
    return hp.median_amount_ngn * float(CHANNEL_AMOUNT_MULTIPLIER[CHANNELS.index(channel)])


def _ordinary_ngn(hp: HiddenProfile, channel: Channel, rng: np.random.Generator) -> float:
    """An amount drawn exactly the way normal traffic draws it."""
    return typical_ngn(hp, channel) * exp(hp.amount_sigma * float(rng.standard_normal()))


def _minor(ngn: float, currency: Currency) -> int:
    value = round(ngn / FX_TO_NGN[currency] * 100)
    return int(min(max(value, MIN_AMOUNT_MINOR), MAX_AMOUNT_MINOR))


def card_currency(city: City) -> Currency:
    """Card payments abroad: GBP in London, USD elsewhere (GHS, AED, ZAR are not in the enum)."""
    if city.country == "NG":
        return Currency.NGN
    return Currency.GBP if city.country == "GB" else Currency.USD


def _new_device(hp: HiddenProfile, rng: np.random.Generator) -> str:
    while True:
        device = HOME_DEVICE_FMT.format(int(rng.integers(0, 16**8)))
        if device not in hp.devices:
            return device


def _owner_device(hp: HiddenProfile, rng: np.random.Generator) -> str:
    second = len(hp.devices) > 1 and rng.random() < OWNER_SECOND_DEVICE_SHARE
    return hp.devices[1] if second else hp.devices[0]


def _attacker_ip(hp: HiddenProfile, rng: np.random.Generator) -> str:
    while True:
        ip = DOC_IPS[int(rng.integers(0, len(DOC_IPS)))]
        if ip not in hp.ip_pool:
            return ip


def _owner_ip(hp: HiddenProfile, rng: np.random.Generator) -> str:
    return hp.ip_pool[int(rng.integers(0, len(hp.ip_pool)))]


def _outside(pool: tuple[Merchant, ...], own: tuple[Merchant, ...]) -> tuple[Merchant, ...]:
    mine = {m.merchant_id for m in own}
    return tuple(m for m in pool if m.merchant_id not in mine)


def _foreign_merchants(hp: HiddenProfile, rng: np.random.Generator, k: int) -> list[Merchant]:
    """k distinct card merchants the owner has never used."""
    pool = _outside(CARD_MERCHANTS, hp.card_merchants)
    idx = rng.choice(len(pool), size=k, replace=False)
    return [pool[i] for i in idx.tolist()]


def _mule(hp: HiddenProfile, rng: np.random.Generator) -> Merchant:
    pool = _outside(PAYEES, hp.payees)
    return pool[int(rng.integers(0, len(pool)))]


def _usual(pool: tuple[Merchant, ...], rng: np.random.Generator) -> Merchant:
    """One of the owner's own merchants or payees, Zipf-weighted like normal traffic."""
    idx = int(np.searchsorted(zipf_cumulative(len(pool)), rng.random(), side="right"))
    return pool[min(idx, len(pool) - 1)]


def _event(
    rng: np.random.Generator,
    ctx: OwnerContext,
    at: datetime,
    channel: Channel,
    ngn: float,
    currency: Currency,
    merchant: Merchant,
    geo: Geo,
    device: str | None,
    ip: str | None,
) -> TransactionEvent:
    online = channel in (Channel.CARD_ONLINE, Channel.TRANSFER)
    return TransactionEvent(
        txn_id=_uuid(rng),
        occurred_at=at,
        account_id=ctx.hp.profile.account_id,
        amount_minor=_minor(ngn, currency),
        currency=currency,
        merchant_id=merchant.merchant_id,
        merchant_category=merchant.mcc,
        channel=channel,
        ip=ip if online else None,
        geo=geo,
        device_id=device if online else None,
    )


def _pick_start(window: Window, duration: timedelta, rng: np.random.Generator) -> datetime | None:
    """Uniform over [earliest, end - duration), whole seconds. None if the window is empty."""
    span = int((window.end - duration - window.earliest).total_seconds())
    if span <= 0:
        return None
    return window.earliest + timedelta(seconds=int(rng.integers(0, span)))


def _owner_clock(day: date, hp: HiddenProfile, rng: np.random.Generator) -> datetime:
    """A moment on a local calendar day, with the hour drawn from the owner's own hour weights."""
    tz = ZoneInfo(hp.profile.home_tz)
    hour = int(rng.choice(24, p=hp.hour_weights))
    minute, second = int(rng.integers(0, 60)), int(rng.integers(0, 60))
    local = datetime.combine(day, clock_time(hour, minute, second), tzinfo=tz)
    return local.astimezone(UTC)


def _owner_start(
    window: Window, duration: timedelta, hp: HiddenProfile, rng: np.random.Generator
) -> datetime | None:
    """Owner-driven twins keep the uniformly drawn day but take an hour the owner would use."""
    drawn = _pick_start(window, duration, rng)
    if drawn is None:
        return None
    day = drawn.astimezone(ZoneInfo(hp.profile.home_tz)).date()
    start = _owner_clock(day, hp, rng)
    latest = window.end - duration
    if start < window.earliest:
        start += timedelta(days=1)
    elif start >= latest:
        start -= timedelta(days=1)
    return start if window.earliest <= start < latest else None


def _first_normal_at_or_after(ctx: OwnerContext, moment: datetime) -> TransactionEvent | None:
    times = [e.occurred_at for e in ctx.normal]
    i = bisect_left(times, moment)
    return ctx.normal[i] if i < len(ctx.normal) else None


def _finish(
    scenario: Scenario,
    events: list[TransactionEvent],
    window: Window,
    suppress: tuple[tuple[datetime, datetime], ...] = (),
) -> Instance | None:
    events.sort(key=lambda e: e.occurred_at)
    instance = Instance(scenario, tuple(events), suppress)
    if instance.start < window.earliest or instance.last >= window.end:
        return None
    return instance


def _offsets(rng: np.random.Generator, n: int, span_s: int) -> list[timedelta]:
    """First event at 0, the rest uniformly inside the span."""
    rest = sorted(int(x) for x in rng.integers(1, span_s, size=n - 1))
    return [timedelta(0), *(timedelta(seconds=s) for s in rest)]


def _gaps(rng: np.random.Generator, n: int, minutes: tuple[float, float]) -> list[timedelta]:
    out, total = [timedelta(0)], timedelta(0)
    for _ in range(n - 1):
        total += timedelta(seconds=round(_uniform(rng, minutes) * 60))
        out.append(total)
    return out


# --------------------------------------------------------------------------- fraud


def build_account_takeover(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    hp, home = ctx.hp, ctx.home
    n = _count(rng, TAKEOVER_EVENTS)
    offsets = _gaps(rng, n, TAKEOVER_GAP_MINUTES)
    start = _pick_start(window, offsets[-1], rng)
    if start is None:
        return None
    if rng.random() < TAKEOVER_DOMESTIC_SHARE:
        cities = [c for c in NIGERIAN_CITIES if _distance_km(home, c) > TAKEOVER_DOMESTIC_MIN_KM]
    else:
        cities = list(FOREIGN_CITIES)
    city = cities[int(rng.integers(0, len(cities)))]
    device, ip = _new_device(hp, rng), _attacker_ip(hp, rng)
    events = []
    for offset in offsets:
        multiplier = _uniform(rng, TAKEOVER_MULTIPLIER)
        if rng.random() < TAKEOVER_TRANSFER_SHARE:
            channel, currency, merchant = Channel.TRANSFER, Currency.NGN, _mule(hp, rng)
        else:
            channel, currency = Channel.CARD_ONLINE, card_currency(city)
            merchant = _foreign_merchants(hp, rng, 1)[0]
        ngn = typical_ngn(hp, channel) * multiplier
        events.append(
            _event(
                rng, ctx, start + offset, channel, ngn, currency, merchant, _geo(city, rng),
                device, ip,
            )
        )  # fmt: skip
    return _finish(Scenario.ACCOUNT_TAKEOVER, events, window)


def build_card_testing(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    hp = ctx.hp
    n = _count(rng, CARD_TESTING_EVENTS)
    offsets = _offsets(rng, n, CARD_TESTING_SPAN_S)
    start = _pick_start(window, offsets[-1], rng)
    if start is None:
        return None
    device, ip = _new_device(hp, rng), _attacker_ip(hp, rng)
    merchants = _foreign_merchants(hp, rng, n)
    events = [
        _event(
            rng, ctx, start + offset, Channel.CARD_ONLINE,
            float(rng.integers(CARD_TESTING_NGN[0], CARD_TESTING_NGN[1] + 1)), Currency.NGN,
            merchant, _geo(ctx.home, rng), device, ip,
        )
        for offset, merchant in zip(offsets, merchants, strict=True)
    ]  # fmt: skip
    return _finish(Scenario.CARD_TESTING, events, window)


def build_impossible_travel(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    hp, home = ctx.hp, ctx.home
    far = [c for c in FOREIGN_CITIES if _distance_km(home, c) > IMPOSSIBLE_MIN_KM]
    city = far[int(rng.integers(0, len(far)))]
    delay = timedelta(seconds=round(_uniform(rng, IMPOSSIBLE_DELAY_MINUTES) * 60))
    moment = _pick_start(window, delay, rng)
    if moment is None:
        return None
    anchor = _first_normal_at_or_after(ctx, moment)
    if anchor is None:
        return None
    if rng.random() < IMPOSSIBLE_CARD_PRESENT_SHARE:
        channel, device, ip = Channel.CARD_PRESENT, None, None
    else:
        channel, device, ip = Channel.CARD_ONLINE, _new_device(hp, rng), _attacker_ip(hp, rng)
    ngn = typical_ngn(hp, channel) * _uniform(rng, IMPOSSIBLE_MULTIPLIER)
    event = _event(
        rng, ctx, anchor.occurred_at + delay, channel, ngn, card_currency(city),
        _foreign_merchants(hp, rng, 1)[0], _geo(city, rng), device, ip,
    )  # fmt: skip
    return _finish(Scenario.IMPOSSIBLE_TRAVEL, [event], window)


def build_velocity_burst(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    hp = ctx.hp
    n = _count(rng, VELOCITY_EVENTS)
    offsets = _offsets(rng, n, VELOCITY_SPAN_S)
    start = _pick_start(window, offsets[-1], rng)
    if start is None:
        return None
    device, ip = _new_device(hp, rng), _attacker_ip(hp, rng)
    events = []
    for offset in offsets:
        if rng.random() < 0.5:
            channel, merchant = Channel.CARD_ONLINE, _foreign_merchants(hp, rng, 1)[0]
        else:
            channel, merchant = Channel.TRANSFER, _mule(hp, rng)
        events.append(
            _event(
                rng, ctx, start + offset, channel, _ordinary_ngn(hp, channel, rng), Currency.NGN,
                merchant, _geo(ctx.home, rng), device, ip,
            )
        )  # fmt: skip
    return _finish(Scenario.VELOCITY_BURST, events, window)


def build_account_drain(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    hp = ctx.hp
    n = _count(rng, DRAIN_EVENTS)
    offsets = _gaps(rng, n, DRAIN_GAP_MINUTES)
    start = _pick_start(window, offsets[-1], rng)
    if start is None:
        return None
    owner_device = rng.random() < DRAIN_OWNER_DEVICE_SHARE  # authorised push payment fraud
    if owner_device:
        device, ip = _owner_device(hp, rng), _owner_ip(hp, rng)
    else:
        device, ip = _new_device(hp, rng), _attacker_ip(hp, rng)
    events = [
        _event(
            rng, ctx, start + offset, Channel.TRANSFER,
            typical_ngn(hp, Channel.TRANSFER) * _uniform(rng, DRAIN_MULTIPLIER), Currency.NGN,
            _mule(hp, rng), _geo(ctx.home, rng), device, ip,
        )
        for offset in offsets
    ]  # fmt: skip
    return _finish(Scenario.ACCOUNT_DRAIN, events, window)


# --------------------------------------------------------------------------- twins


def _trip_event(
    ctx: OwnerContext, rng: np.random.Generator, at: datetime, city: City
) -> TransactionEvent:
    """A genuine purchase or transfer by the owner while abroad, on their own device."""
    hp = ctx.hp
    kind = int(rng.choice(3, p=TRIP_CHANNEL_WEIGHTS))
    if kind == 0:  # shopping in person at a local merchant the owner has never used
        channel, merchant = Channel.CARD_PRESENT, _foreign_merchants(hp, rng, 1)[0]
        currency = card_currency(city)
    elif kind == 1:
        channel, merchant = Channel.CARD_ONLINE, _usual(hp.card_merchants, rng)
        currency = card_currency(city)
    else:
        channel, merchant, currency = Channel.TRANSFER, _usual(hp.payees, rng), Currency.NGN
    return _event(
        rng, ctx, at, channel, _ordinary_ngn(hp, channel, rng), currency, merchant,
        _geo(city, rng), _owner_device(hp, rng), _owner_ip(hp, rng),
    )  # fmt: skip


@dataclass(frozen=True)
class _Leg:
    city: City
    gap: timedelta  # minimum time from the last event at the previous place
    settle: timedelta  # extra time before the first event at this city
    days: int  # 0 for a connection: one airport purchase, then fly on


def _connection_event(
    ctx: OwnerContext, rng: np.random.Generator, at: datetime, city: City
) -> TransactionEvent:
    """One in-person purchase at an airport shop during a layover."""
    hp = ctx.hp
    return _event(
        rng, ctx, at, Channel.CARD_PRESENT, _ordinary_ngn(hp, Channel.CARD_PRESENT, rng),
        card_currency(city), _foreign_merchants(hp, rng, 1)[0], _geo(city, rng), None, None,
    )  # fmt: skip


def connection_city(home: City, first: City, second: City) -> City:
    """The foreign city, other than the two destinations, that makes the shortest route from
    home to the first destination."""
    options = [c for c in FOREIGN_CITIES if c not in (first, second)]
    return min(options, key=lambda c: _distance_km(home, c) + _distance_km(c, first))


def _build_trip(
    scenario: Scenario,
    ctx: OwnerContext,
    window: Window,
    rng: np.random.Generator,
    legs: list[_Leg],
    return_gap: timedelta,
) -> Instance | None:
    """Fly out after a real home event, spend days abroad, fly back. Home traffic in between is
    suppressed, so no legitimate event implies more than 700 km/h (ADR-012 D4)."""
    hp = ctx.hp
    bound = sum((leg.gap + leg.settle + timedelta(days=leg.days) for leg in legs), return_gap)
    moment = _pick_start(window, bound, rng)
    if moment is None:
        return None
    anchor = _first_normal_at_or_after(ctx, moment)  # the owner's last home event before leaving
    if anchor is None:
        return None
    events: list[TransactionEvent] = []
    previous = anchor.occurred_at
    for leg in legs:
        first = previous + leg.gap + leg.settle
        if leg.days == 0:
            events.append(_connection_event(ctx, rng, first, leg.city))
            previous = first
            continue
        leg_end = first + timedelta(days=leg.days)
        times = [first]
        tz = ZoneInfo(leg.city.tz)
        day0 = first.astimezone(tz).date()
        for k in range(leg.days + 1):
            for _ in range(int(rng.poisson(hp.txns_per_day))):
                hour = int(rng.choice(24, p=hp.hour_weights))
                local = datetime.combine(
                    day0 + timedelta(days=k),
                    clock_time(hour, int(rng.integers(0, 60)), int(rng.integers(0, 60))),
                    tzinfo=tz,
                )
                at = local.astimezone(UTC)
                if first < at < leg_end:
                    times.append(at)
        times.sort()
        events.extend(_trip_event(ctx, rng, at, leg.city) for at in times)
        previous = times[-1]
    until = previous + return_gap
    return _finish(scenario, events, window, suppress=((anchor.occurred_at, until),))


def build_legit_traveler(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    """Twin of takeover: foreign geography, but the owner's own device and normal amounts.
    A two-country trip flies out through a connecting airport and buys one thing there."""
    first_city = FOREIGN_CITIES[int(rng.integers(0, len(FOREIGN_CITIES)))]
    cities = [first_city]
    legs, previous = [], ctx.home
    if rng.random() < TRAVELER_TWO_COUNTRY_SHARE:
        others = [c for c in FOREIGN_CITIES if c != first_city]
        cities.append(others[int(rng.integers(0, len(others)))])
        if cities[0] == ACCRA:  # a short hop from Nigeria: fly there last, not via a third country
            cities.reverse()
        hub = connection_city(ctx.home, cities[0], cities[1])
        layover = timedelta(seconds=round(_uniform(rng, CONNECTION_LAYOVER_HOURS) * 3600))
        legs.append(_Leg(hub, flight_gap(_distance_km(previous, hub)), layover, 0))
        previous = hub
    for city in cities:
        settle = timedelta(seconds=round(_uniform(rng, TRAVELER_SETTLE_HOURS) * 3600))
        gap = flight_gap(_distance_km(previous, city))
        legs.append(_Leg(city, gap, settle, _count(rng, TRAVELER_DAYS)))
        previous = city
    return_gap = flight_gap(_distance_km(previous, ctx.home))
    return _build_trip(Scenario.LEGIT_TRAVELER, ctx, window, rng, legs, return_gap)


def build_long_haul_travel(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    """Twin of impossible travel: the same far cities, reached at a believable speed."""
    far = [c for c in FOREIGN_CITIES if _distance_km(ctx.home, c) > IMPOSSIBLE_MIN_KM]
    city = far[int(rng.integers(0, len(far)))]
    gap = long_haul_gap(_distance_km(ctx.home, city))
    stretched = gap * _uniform(rng, LONG_HAUL_GAP_STRETCH)
    legs = [_Leg(city, stretched, timedelta(0), _count(rng, LONG_HAUL_DAYS))]
    return _build_trip(Scenario.LONG_HAUL_TRAVEL, ctx, window, rng, legs, gap)


def build_device_upgrade(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    """Twin of takeover: a new device, but at home, at the owner's merchants and amounts."""
    hp = ctx.hp
    n = _count(rng, UPGRADE_EVENTS)
    start = _owner_start(window, timedelta(days=UPGRADE_FOLLOW_DAYS + 1), hp, rng)
    if start is None:
        return None
    tz = ZoneInfo(hp.profile.home_tz)
    day0 = start.astimezone(tz).date()
    times = [start] + sorted(
        _owner_clock(day0 + timedelta(days=int(rng.integers(1, UPGRADE_FOLLOW_DAYS + 1))), hp, rng)
        for _ in range(n - 1)
    )
    device, events = _new_device(hp, rng), []
    for at in times:
        if rng.random() < 0.5:
            channel, merchant = Channel.CARD_ONLINE, _usual(hp.card_merchants, rng)
        else:
            channel, merchant = Channel.TRANSFER, _usual(hp.payees, rng)
        events.append(
            _event(
                rng, ctx, at, channel, _ordinary_ngn(hp, channel, rng), Currency.NGN, merchant,
                _geo(ctx.home, rng), device, _owner_ip(hp, rng),
            )
        )  # fmt: skip
    return _finish(Scenario.DEVICE_UPGRADE, events, window)


def build_shopping_burst(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    """Twin of card testing: several card purchases in an hour, at normal amounts."""
    hp = ctx.hp
    n = _count(rng, SHOPPING_EVENTS)
    offsets = _offsets(rng, n, SHOPPING_SPAN_S)
    start = _owner_start(window, offsets[-1], hp, rng)
    if start is None:
        return None
    events = []
    for offset in offsets:
        online = rng.random() < SHOPPING_ONLINE_SHARE
        channel = Channel.CARD_ONLINE if online else Channel.CARD_PRESENT
        events.append(
            _event(
                rng, ctx, start + offset, channel, _ordinary_ngn(hp, channel, rng), Currency.NGN,
                _usual(hp.card_merchants, rng), _geo(ctx.home, rng), _owner_device(hp, rng),
                _owner_ip(hp, rng),
            )
        )  # fmt: skip
    return _finish(Scenario.SHOPPING_BURST, events, window)


def build_salary_day(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    """Twin of velocity burst: a run of bill-payment transfers to the owner's own payees."""
    hp = ctx.hp
    n = _count(rng, SALARY_EVENTS)
    offsets = _offsets(rng, n, SALARY_SPAN_S)
    start = _owner_start(window, offsets[-1], hp, rng)
    if start is None:
        return None
    billers = hp.utilities + hp.payees
    device = _owner_device(hp, rng)
    events = [
        _event(
            rng, ctx, start + offset, Channel.TRANSFER,
            _ordinary_ngn(hp, Channel.TRANSFER, rng), Currency.NGN,
            billers[int(rng.integers(0, len(billers)))], _geo(ctx.home, rng), device,
            _owner_ip(hp, rng),
        )
        for offset in offsets
    ]  # fmt: skip
    return _finish(Scenario.SALARY_DAY, events, window)


def build_rent_payment(
    ctx: OwnerContext, window: Window, rng: np.random.Generator
) -> Instance | None:
    """Twin of account drain: one large transfer, but to a payee the owner already pays."""
    hp = ctx.hp
    start = _owner_start(window, timedelta(0), hp, rng)
    if start is None:
        return None
    event = _event(
        rng, ctx, start, Channel.TRANSFER,
        typical_ngn(hp, Channel.TRANSFER) * _uniform(rng, RENT_MULTIPLIER), Currency.NGN,
        _usual(hp.payees, rng), _geo(ctx.home, rng), _owner_device(hp, rng), _owner_ip(hp, rng),
    )  # fmt: skip
    return _finish(Scenario.RENT_PAYMENT, [event], window)


BUILDERS: dict[Scenario, Builder] = {
    Scenario.ACCOUNT_TAKEOVER: build_account_takeover,
    Scenario.CARD_TESTING: build_card_testing,
    Scenario.IMPOSSIBLE_TRAVEL: build_impossible_travel,
    Scenario.VELOCITY_BURST: build_velocity_burst,
    Scenario.ACCOUNT_DRAIN: build_account_drain,
    Scenario.LEGIT_TRAVELER: build_legit_traveler,
    Scenario.DEVICE_UPGRADE: build_device_upgrade,
    Scenario.SHOPPING_BURST: build_shopping_burst,
    Scenario.LONG_HAUL_TRAVEL: build_long_haul_travel,
    Scenario.SALARY_DAY: build_salary_day,
    Scenario.RENT_PAYMENT: build_rent_payment,
}
