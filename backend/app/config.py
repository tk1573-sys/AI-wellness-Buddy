"""
Application configuration loaded from environment variables.

All settings have sensible defaults for local development.  In production
supply the values via a .env file or real environment variables so that
secrets never appear in source code.
"""

from __future__ import annotations

from functools import lru_cache
import os

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # ------------------------------------------------------------------ #
    # Application
    # ------------------------------------------------------------------ #
    APP_NAME: str = "AI Wellness Buddy"
    APP_VERSION: str = "2.0.0"
    DEBUG: bool = False
    DEMO_MODE: bool = False

    # ------------------------------------------------------------------ #
    # API
    # ------------------------------------------------------------------ #
    API_PREFIX: str = "/api/v1"
    ALLOWED_ORIGINS: list[str] = [
        "http://localhost:3000",
    ]

    @field_validator("ALLOWED_ORIGINS", mode="before")
    @classmethod
    def _parse_allowed_origins(cls, v: object) -> list[str]:
        """Accept both a JSON array and a plain comma-separated string.

        Railway (and most PaaS providers) store env vars as plain strings.
        When ALLOWED_ORIGINS is set to a bare URL like
        ``https://app.vercel.app`` pydantic-settings would fail to parse it
        as ``list[str]``.  This validator normalises all of the following
        forms to a proper list:

        - Already a list: returned as-is.
        - JSON array string: ``["https://a.com","https://b.com"]``
        - Comma-separated string: ``https://a.com,https://b.com``
        - Single URL string: ``https://a.com``
        """
        if isinstance(v, list):
            return v
        if isinstance(v, str):
            stripped = v.strip()
            if stripped.startswith("["):
                import json  # noqa: PLC0415
                return json.loads(stripped)
            return [origin.strip() for origin in stripped.split(",") if origin.strip()]
        raise ValueError(
            f"ALLOWED_ORIGINS must be a list, a JSON array string, or a comma-separated "
            f"string of URLs; got {type(v).__name__!r}"
        )

    # Set this to your Vercel (or other) frontend URL so the browser
    # CORS preflight succeeds.  Example:
    #   FRONTEND_URL=https://ai-wellness-buddy.vercel.app
    FRONTEND_URL: str = ""

    # ------------------------------------------------------------------ #
    # Security / JWT
    # ------------------------------------------------------------------ #
    SECRET_KEY: str
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # ------------------------------------------------------------------ #
    # Database
    # ------------------------------------------------------------------ #
    DATABASE_URL: str = "sqlite+aiosqlite:///./wellness.db"
    # For PostgreSQL use: postgresql+asyncpg://user:pass@host:5432/dbname

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def _ensure_async_driver(cls, v: str) -> str:
        """Rewrite bare postgres(ql):// URLs to use the asyncpg driver.

        Render's ``fromDatabase.connectionString`` property returns
        ``postgres://...`` (the standard libpq / psycopg2 format).
        SQLAlchemy's asyncio extension requires an async driver prefix;
        without it the engine raises:
          InvalidRequestError: The asyncio extension requires an async driver …
        """
        if v.startswith("postgres://"):
            return v.replace("postgres://", "postgresql+asyncpg://", 1)
        if v.startswith("postgresql://"):
            return v.replace("postgresql://", "postgresql+asyncpg://", 1)
        return v

    # ------------------------------------------------------------------ #
    # Safety layer
    # ------------------------------------------------------------------ #
    CRISIS_CONFIDENCE_THRESHOLD: float = 0.6
    HIGH_RISK_ESCALATION_MESSAGE: str = (
        "I'm concerned about your wellbeing. "
        "Please reach out to a professional: "
        "988 Suicide & Crisis Lifeline (call or text 988) or "
        "Crisis Text Line (text HOME to 741741)."
    )

    # ------------------------------------------------------------------ #
    # Rate limiting (slowapi / limits syntax)
    # ------------------------------------------------------------------ #
    RATELIMIT_ENABLED: bool = True
    RATE_LIMIT_AUTH: str = "5/minute"      # signup + login
    RATE_LIMIT_PREDICT: str = "30/minute"  # emotion prediction
    RATE_LIMIT_CHAT: str = "20/minute"     # chat messages

    # ------------------------------------------------------------------ #
    # Environment
    # ------------------------------------------------------------------ #
    ENV: str = "development"

    # ------------------------------------------------------------------ #
    # Logging
    # ------------------------------------------------------------------ #
    LOG_LEVEL: str = "INFO"

    # ------------------------------------------------------------------ #
    # Low-memory mode (Railway free tier safe mode)
    # ------------------------------------------------------------------ #
    # When enabled, transformer-based model loading is disabled and the app
    # uses lightweight keyword/rule-based fallbacks.
    LOW_MEMORY_MODE: bool | None = None

    # ------------------------------------------------------------------ #
    # Guardian Alert — email (SMTP / SendGrid-ready)
    # ------------------------------------------------------------------ #
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USE_TLS: bool = True
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = "no-reply@ai-wellness-buddy.app"

    # ------------------------------------------------------------------ #
    # Guardian Alert — WhatsApp (Twilio-ready)
    # ------------------------------------------------------------------ #
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_WHATSAPP_FROM: str = ""   # e.g. "+14155238886" (Twilio sandbox)

    # ------------------------------------------------------------------ #
    # HuggingFace
    # ------------------------------------------------------------------ #
    # Set to a HuggingFace access token to pull gated models without rate
    # limits.  Railway: add HF_TOKEN as an environment variable.
    # https://huggingface.co/settings/tokens
    HF_TOKEN: str = ""

    # ------------------------------------------------------------------ #
    # Gemini (low-memory conversational generation)
    # ------------------------------------------------------------------ #
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-1.5-flash"
    LLM_PROVIDER: str = "gemini"

    # ------------------------------------------------------------------ #
    # Guardian Alert — escalation thresholds
    # ------------------------------------------------------------------ #
    # Minimum number of consecutive distress sessions before auto-alerting
    GUARDIAN_DISTRESS_SESSION_THRESHOLD: int = 3
    # Minimum risk-score spike (0-1 scale) that triggers an auto-alert
    GUARDIAN_RISK_SPIKE_THRESHOLD: float = 0.4
    # Minimum risk score required for a "high" risk_level to auto-trigger an alert.
    # Prevents marginal "high" emotion classifications from firing alerts.
    # "critical" always triggers regardless of score.
    GUARDIAN_HIGH_RISK_MIN_SCORE: float = 0.65
    # Minimum minutes that must pass between two successfully sent alerts for the
    # same user.  Prevents alert storms and duplicate notifications.
    GUARDIAN_ALERT_COOLDOWN_MINUTES: int = 30

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @model_validator(mode="after")
    def _default_low_memory_mode_for_railway_production(self) -> "Settings":
        if self.DEMO_MODE:
            self.DATABASE_URL = "sqlite+aiosqlite:///./wellness.db"

        if self.LOW_MEMORY_MODE is not None:
            return self

        is_production = self.ENV.lower() == "production"
        is_railway = any(
            os.getenv(name)
            for name in (
                "RAILWAY_ENVIRONMENT",
                "RAILWAY_PROJECT_ID",
                "RAILWAY_SERVICE_ID",
                "RAILWAY_STATIC_URL",
            )
        )
        self.LOW_MEMORY_MODE = bool(is_production and is_railway)
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
