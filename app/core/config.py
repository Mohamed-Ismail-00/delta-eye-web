"""
core/config.py
--------------
Central configuration loader for the Smart Agriculture Data Platform backend.
Reads from .env.backend via environment variables.
All other modules should import settings from here — never read os.getenv directly.
"""

from pydantic import model_validator
from pydantic_settings import BaseSettings

# Values written in this file: fine on a laptop, never on a public server.
DEFAULT_SECRET_KEY = "change-this-in-production"
DEFAULT_ENCRYPTION_KEY = "HZxV7QmRx6NfBz3kYvP9CG1oTqLU5WwD4JdAeI2nMs0="  # gitleaks:allow (public dev default; refused when APP_ENV=production)
DEFAULT_DATABASE_URL = "postgresql+psycopg2://agri_user:agri_pass@postgres:5432/agriculture"


class Settings(BaseSettings):
    # Application
    APP_ENV: str = "development"

    # Database
    DATABASE_URL: str = DEFAULT_DATABASE_URL

    # JWT / Auth
    SECRET_KEY: str = DEFAULT_SECRET_KEY
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Admin account created on first startup (leave empty to create none)
    ADMIN_EMAIL: str = ""
    ADMIN_PASSWORD: str = ""

    # Security — API key encryption at rest (Fernet symmetric)
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # IMPORTANT: Set this in .env.backend in production — never use the default!
    ENCRYPTION_KEY: str = DEFAULT_ENCRYPTION_KEY

    # CORS — comma-separated list of allowed origins (empty = allow all, dev only!)
    # Example: "http://localhost:5173,https://yourapp.com"
    CORS_ORIGINS: str = ""

    # External services
    OPENAI_API_KEY: str = ""
    LOG_LEVEL: str = "INFO"
    LAND_MONITOR_INTERVAL_MINUTES: int = 1440

    # AI — auto-analyze interval for the scheduler (hours between stale insight refresh)
    AI_AUTO_ANALYZE_HOURS: int = 6
    # AI insights are considered stale after this many hours
    AI_INSIGHT_STALE_HOURS: int = 24

    # Sentinel-2 / Copernicus Data Space
    COPERNICUS_CLIENT_ID: str = ""
    COPERNICUS_CLIENT_SECRET: str = ""

    # Google OAuth 2.0 — Web client ID used as ID-token audience (must match frontend)
    GOOGLE_CLIENT_ID: str = ""
    # Optional extra audiences (comma-separated web client IDs), e.g. Firebase web client
    GOOGLE_CLIENT_IDS: str = ""
    GOOGLE_CLIENT_SECRET: str = ""  # Optional, used if switching to full OAuth code flow later

    # Satellite monitoring
    SATELLITE_IMAGE_INTERVAL_DAYS: int = 5
    SATELLITE_MAX_CLOUD_COVER_PCT: float = 30.0

    # Analysis thresholds
    NDVI_ANOMALY_DROP_THRESHOLD: float = 0.15
    CLIMATE_STRESS_TEMP_THRESHOLD: float = 40.0
    DROUGHT_RAINFALL_THRESHOLD_MM: float = 2.0

    # Reference data path
    CROP_PROFILES_PATH: str = "data/reference/crop_profiles.json"

    # hide_input_in_errors: a settings error must never print the values (they are secrets)
    model_config = {"env_file": ".env.backend", "extra": "ignore", "hide_input_in_errors": True}

    @model_validator(mode="after")
    def _production_needs_real_secrets(self) -> "Settings":
        """With APP_ENV=production the server refuses to start on the defaults written in this file.
        The error names the settings only, never their values."""
        if self.APP_ENV.strip().lower() != "production":
            return self
        problems = []
        if self.SECRET_KEY == DEFAULT_SECRET_KEY or len(self.SECRET_KEY) < 32:
            problems.append("SECRET_KEY must be set to a random value of at least 32 characters")
        if self.ENCRYPTION_KEY == DEFAULT_ENCRYPTION_KEY:
            problems.append("ENCRYPTION_KEY must be set to a new Fernet key")
        else:
            from cryptography.fernet import Fernet

            try:
                Fernet(self.ENCRYPTION_KEY.encode())
            except (ValueError, TypeError):
                problems.append("ENCRYPTION_KEY is not a valid Fernet key")
        origins = [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]
        if not origins or "*" in origins:
            problems.append("CORS_ORIGINS must list the allowed sites (no '*')")
        if self.DATABASE_URL.startswith("sqlite") or self.DATABASE_URL == DEFAULT_DATABASE_URL:
            problems.append("DATABASE_URL must point to the production database")
        if problems:
            raise ValueError("Unsafe production settings: " + "; ".join(problems))
        return self


# Singleton instance — import this everywhere
settings = Settings()
