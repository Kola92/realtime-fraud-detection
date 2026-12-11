"""Reference locations and distance math, shared by the generator and the feature code."""

from dataclasses import dataclass
from math import asin, cos, radians, sin, sqrt

EARTH_RADIUS_KM = 6371.0088


@dataclass(frozen=True)
class City:
    name: str
    country: str
    lat: float
    lon: float
    tz: str


NIGERIAN_CITIES: tuple[City, ...] = (
    City("Lagos", "NG", 6.5244, 3.3792, "Africa/Lagos"),
    City("Abuja", "NG", 9.0765, 7.3986, "Africa/Lagos"),
    City("Port Harcourt", "NG", 4.8156, 7.0498, "Africa/Lagos"),
    City("Ibadan", "NG", 7.3775, 3.9470, "Africa/Lagos"),
    City("Kano", "NG", 12.0022, 8.5920, "Africa/Lagos"),
    City("Enugu", "NG", 6.4584, 7.5464, "Africa/Lagos"),
    City("Benin City", "NG", 6.3350, 5.6037, "Africa/Lagos"),
    City("Kaduna", "NG", 10.5105, 7.4165, "Africa/Lagos"),
)
HOME_CITY_WEIGHTS: tuple[float, ...] = (0.40, 0.18, 0.10, 0.09, 0.08, 0.05, 0.05, 0.05)

FOREIGN_CITIES: tuple[City, ...] = (
    City("London", "GB", 51.5074, -0.1278, "Europe/London"),
    City("New York", "US", 40.7128, -74.0060, "America/New_York"),
    City("Accra", "GH", 5.6037, -0.1870, "Africa/Accra"),
    City("Dubai", "AE", 25.2048, 55.2708, "Asia/Dubai"),
    City("Johannesburg", "ZA", -26.2041, 28.0473, "Africa/Johannesburg"),
)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = radians(lat1), radians(lat2)
    dphi = phi2 - phi1
    dlmb = radians(lon2 - lon1)
    a = sin(dphi / 2) ** 2 + cos(phi1) * cos(phi2) * sin(dlmb / 2) ** 2
    return 2 * EARTH_RADIUS_KM * asin(sqrt(a))
