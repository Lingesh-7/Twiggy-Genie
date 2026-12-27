import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Load project-root .env before Settings reads os.getenv (real env still wins).
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)


@dataclass(frozen=True)
class Settings:
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./twiggy.db")
    jwt_secret: str = os.getenv("JWT_SECRET", "dev-secret-change-in-production")
    jwt_expire_minutes: int = int(os.getenv("JWT_EXPIRE_MINUTES", "10080"))  # 7 days
    confirmation_ttl_minutes: int = int(os.getenv("CONFIRMATION_TTL_MINUTES", "10"))
    # LLM chain: OpenRouter (primary, its own models[] fallback) -> Groq -> Gemini.
    # The LLM is used ONLY for intent extraction (no side effects); code decides and acts.
    openrouter_api_key: str = os.getenv("OPENROUTER_API_KEY", "")
    openrouter_model: str = os.getenv("OPENROUTER_MODEL", "openai/gpt-4o-mini")
    groq_api_key: str = os.getenv("GROQ_API_KEY", "")
    groq_model: str = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    # Free weather API (no key required): https://open-meteo.com
    weather_enabled: bool = os.getenv("WEATHER_ENABLED", "1") not in ("0", "false", "False")


settings = Settings()

# City centroids (fallback ETA anchor when a profile has no street coordinates).
CITY_CENTROIDS = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}
# Average delivery speed km/h used for travel-time ETA.
DELIVERY_SPEED_KMH = 25.0
