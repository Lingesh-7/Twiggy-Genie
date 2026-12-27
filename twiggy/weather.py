"""Weather suggestions via Open-Meteo: free, no API key required.

https://open-meteo.com/en/docs — GET /v1/forecast?latitude=..&longitude=..&current=temperature_2m,weather_code
City coordinates reuse the same centroids as ETA calculations, so no new
location handling is introduced. Any failure degrades silently: ordering is
never blocked by weather being unavailable.
"""

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from .config import CITY_CENTROIDS, settings

WORLD_DESCRIPTIONS = [
    (0, "clear sky"), (1, "mostly clear"), (2, "partly cloudy"), (3, "overcast"),
    (45, "foggy"), (48, "foggy"), (51, "light drizzle"), (53, "drizzle"), (55, "drizzle"),
    (61, "light rain"), (63, "rain"), (65, "heavy rain"), (66, "freezing rain"), (67, "freezing rain"),
    (71, "light snow"), (73, "snow"), (75, "heavy snow"), (77, "snow grains"),
    (80, "rain showers"), (81, "rain showers"), (82, "heavy rain showers"),
    (85, "snow showers"), (86, "snow showers"), (95, "thunderstorm"), (96, "thunderstorm with hail"),
    (99, "thunderstorm with hail"),
]
WEATHER_CODES = dict(WORLD_DESCRIPTIONS)
_CACHE: dict[str, tuple[float, dict]] = {}
TTL_SECONDS = 900


def ist_hour() -> int:
    """Current hour in Asia/Kolkata — time-of-day features must not depend on
    the server's local timezone (e.g. UTC on Render vs IST for the user)."""
    return datetime.now(ZoneInfo("Asia/Kolkata")).hour


def _describe(code: int) -> str:
    return WEATHER_CODES.get(code, "unknown")


def get_weather(city: str) -> dict | None:
    if not settings.weather_enabled or city not in CITY_CENTROIDS:
        return None
    cached = _CACHE.get(city)
    if cached and time.time() - cached[0] < TTL_SECONDS:
        return cached[1]
    lat, lng = CITY_CENTROIDS[city]
    try:
        resp = httpx.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": lat, "longitude": lng,
                    "current": "temperature_2m,weather_code,precipitation", "timezone": "Asia/Kolkata"},
            timeout=5,
        )
        resp.raise_for_status()
        cur = resp.json().get("current", {})
        out = {"city": city, "temperature_c": cur.get("temperature_2m"),
               "weather_code": cur.get("weather_code"),
               "condition": _describe(int(cur.get("weather_code", -1))),
               "precipitation_mm": cur.get("precipitation")}
        _CACHE[city] = (time.time(), out)
        return out
    except Exception:
        return None


def suggest_for_weather(weather: dict | None, hour: int) -> str | None:
    """Deterministic mapping in code — the LLM presents it, never invents weather."""
    if not weather:
        return None
    code = weather.get("weather_code") or -1
    rainy = code in (51, 53, 55, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99)
    temp = weather.get("temperature_c") or 25
    if rainy:
        mood = "Baarish ho rahi hai — garma-garam pakode ya spicy noodles?"
    elif temp >= 33:
        mood = "Bahut garmi hai — kuch light aur thanda, jaise cold coffee ya salad?"
    elif temp <= 16:
        mood = "Thand hai — kuch warm aur comforting try karein?"
    elif 5 <= hour < 11:
        mood = "Mausam pleasant hai — breakfast mein idli, dosa ya upma?"
    elif 11 <= hour < 16:
        mood = "Mausam pleasant hai — light lunch ke liye thali ya biryani?"
    elif 16 <= hour < 19:
        mood = "Mausam pleasant hai — shaam ko chaat ya pakode kaisa rahega?"
    else:
        mood = "Mausam clear hai — dinner mein kuch comforting try karein?"
    if 5 <= hour < 11:
        when = "breakfast ke liye"
    elif 11 <= hour < 16:
        when = "lunch ke liye"
    elif 16 <= hour < 19:
        when = "evening snack ke liye"
    else:
        when = "dinner ke liye"
    return f"{mood} ({when}, {weather['city']}: {weather['condition']}, {temp}°C)"
