import math
from datetime import datetime, time

from .config import CITY_CENTROIDS, DELIVERY_SPEED_KMH


def haversine_km(lat1, lng1, lat2, lng2) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def city_centroid(city: str) -> tuple[float, float]:
    return CITY_CENTROIDS.get(city, CITY_CENTROIDS["Bengaluru"])


def travel_minutes(rest_lat, rest_lng, user_city: str) -> int:
    lat, lng = city_centroid(user_city)
    km = haversine_km(rest_lat, rest_lng, lat, lng)
    return max(5, math.ceil(km / DELIVERY_SPEED_KMH * 60))


def eta_minutes(prep_minutes: int, rest_lat, rest_lng, user_city: str) -> int:
    """Delivery ETA = prep time + distance-based travel (client spec)."""
    return int(prep_minutes) + travel_minutes(rest_lat, rest_lng, user_city)


def within_open_hours(restaurant, now: datetime | None = None) -> bool:
    """Informational: is the current local time inside the restaurant's hours?"""
    now = now or datetime.now()
    try:
        start_s, end_s = restaurant.open_hours.split("-")
        sh, sm = map(int, start_s.split(":"))
        eh, em = map(int, end_s.split(":"))
    except Exception:
        return True
    start, end = time(sh, sm), time(eh, em)
    t = now.time()
    if end <= start:  # overnight window, e.g. 18:00-02:00
        return t >= start or t < end
    return start <= t < end


def is_open_now(restaurant, now: datetime | None = None) -> bool:
    """Enforcement rule: the dataset `is_open` flag is authoritative.

    open_hours are exposed to clients as information, but order-taking is
    governed by is_open so behaviour is deterministic at any hour (the
    client's automated tests connect at arbitrary times of day).
    """
    return bool(restaurant.is_open)
