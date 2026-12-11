import pytest

from fraudsvc.core.geo import FOREIGN_CITIES, HOME_CITY_WEIGHTS, NIGERIAN_CITIES, haversine_km


def test_weights_sum_to_one_and_match_cities():
    assert len(HOME_CITY_WEIGHTS) == len(NIGERIAN_CITIES)
    assert sum(HOME_CITY_WEIGHTS) == pytest.approx(1.0)


def test_zero_distance_to_self():
    assert haversine_km(6.5, 3.4, 6.5, 3.4) == 0


def test_lagos_to_abuja_is_about_525km():
    lagos, abuja = NIGERIAN_CITIES[0], NIGERIAN_CITIES[1]
    assert haversine_km(lagos.lat, lagos.lon, abuja.lat, abuja.lon) == pytest.approx(526, abs=10)


def test_lagos_to_london_is_over_5000km():
    lagos, london = NIGERIAN_CITIES[0], FOREIGN_CITIES[0]
    assert haversine_km(lagos.lat, lagos.lon, london.lat, london.lon) > 5000
