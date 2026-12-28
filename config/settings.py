"""config/settings.py
Central application configuration loaded from environment variables.
"""

import ipaddress
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings  # pip: pydantic-settings


MIN_SECRET_LENGTH = 32


def split_list(value: str) -> list[str]:
    """'a, b' -> ['a', 'b']"""
    return [item.strip() for item in value.split(",") if item.strip()]


class Settings(BaseSettings):
    # ── Groq ──────────────────────────────────────────────────────────────────
    groq_api_key: str = Field(..., env="GROQ_API_KEY")

    # The ONLY place model names are written. When Groq retires one, change it here
    # or set GROQ_MAIN_MODEL / GROQ_FAST_MODEL in .env.
    groq_main_model: str = "openai/gpt-oss-120b"  # Research, Analyst, Writer
    groq_fast_model: str = "openai/gpt-oss-20b"   # Watchdog

    # How long a model "thinks" first: low, medium or high.
    # Set to empty for a model without a thinking step.
    groq_reasoning_effort: str = "low"

    # Web search for market news. Empty = use the free DuckDuckGo search instead.
    tavily_api_key: str = ""

    # ── Research agent service (A2A) ──────────────────────────────────────────
    # Address of the separate Research service, e.g. http://127.0.0.1:9001
    # Empty = run the Research agent inside this app.
    research_agent_url: str = ""
    # Shared secret. Both apps need the same value (at least 32 characters).
    research_agent_token: str = ""
    # Seconds the main app waits. Keep it above the service's own 60-second limit.
    research_agent_timeout: float = 75

    # ── Application ───────────────────────────────────────────────────────────
    app_host: str = Field("0.0.0.0", env="APP_HOST")
    app_port: int = Field(8000, env="APP_PORT")
    app_env: str = Field("development", env="APP_ENV")

    # ── Database ──────────────────────────────────────────────────────────────
    database_url: str = Field(
        "sqlite+aiosqlite:///./data/app.db", env="DATABASE_URL"
    )

    # ── Auth / JWT ────────────────────────────────────────────────────────────
    # Signs every login. Anyone who guesses it can log in as anybody.
    jwt_secret_key: str = Field(..., env="JWT_SECRET_KEY")
    jwt_algorithm: str = Field("HS256", env="JWT_ALGORITHM")
    jwt_expire_hours: int = Field(8, env="JWT_EXPIRE_HOURS")

    # ── Going online ──────────────────────────────────────────────────────────
    # Other websites that may call the API, separated by commas, like
    # https://portal.example.com   Empty = only the app's own pages.
    allowed_origins: str = ""
    # Addresses of YOUR proxy (Nginx), separated by commas, like 127.0.0.1
    # Only these may tell us a visitor's real IP. Empty = believe nobody.
    trusted_proxies: str = ""
    # Daily reports each company may create per day. Protects the AI limit.
    max_reports_per_day: int = Field(3, ge=1)
    # Check-in tries each employee has per day. A blocked try is not saved, but it
    # still used an AI call.
    max_checkin_tries_per_day: int = Field(5, ge=1)
    # Whoever creates a company must know this code. Empty = company signup is closed.
    company_signup_code: str = ""

    # ── Governance ────────────────────────────────────────────────────────────
    # GOVERNANCE_MODE: "enforce" blocks policy violations, "shadow" only logs them
    governance_mode: Literal["shadow", "enforce"] = "enforce"

    # ── Tracing ───────────────────────────────────────────────────────────────
    # OTEL_MODE: off, console (print traces) or otlp (send them to e.g. Jaeger)
    otel_mode: Literal["off", "console", "otlp"] = "off"
    otel_exporter_otlp_endpoint: str = "http://localhost:4318"

    # ── Config template ───────────────────────────────────────────────────────
    config_template: str = Field("tech_company.yaml", env="CONFIG_TEMPLATE")

    # ── File uploads ──────────────────────────────────────────────────────────
    upload_dir: str = Field("uploads", env="UPLOAD_DIR")

    # ── Checks at startup ─────────────────────────────────────────────────────
    @field_validator("jwt_secret_key")
    @classmethod
    def _secret_is_long_enough(cls, value: str) -> str:
        if len(value.strip()) < MIN_SECRET_LENGTH:
            raise ValueError(
                f"JWT_SECRET_KEY must have at least {MIN_SECRET_LENGTH} characters. Create one "
                'with: python3 -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        return value

    @field_validator("company_signup_code")
    @classmethod
    def _signup_code_is_long_enough(cls, value: str) -> str:
        value = value.strip()
        if value and len(value) < MIN_SECRET_LENGTH:
            raise ValueError(
                f"COMPANY_SIGNUP_CODE must have at least {MIN_SECRET_LENGTH} characters, "
                "or be empty to close company signup"
            )
        return value

    @field_validator("allowed_origins")
    @classmethod
    def _origins_are_websites(cls, value: str) -> str:
        for origin in split_list(value):
            parts = urlsplit(origin)
            if parts.scheme not in ("http", "https") or origin != f"{parts.scheme}://{parts.netloc}":
                raise ValueError(
                    "ALLOWED_ORIGINS needs full addresses without a path or a final slash, "
                    "like https://portal.example.com ('*' is not allowed)"
                )
        return value

    @field_validator("trusted_proxies")
    @classmethod
    def _proxies_are_addresses(cls, value: str) -> str:
        for proxy in split_list(value):
            try:
                network = ipaddress.ip_network(proxy)
            except ValueError:
                raise ValueError("TRUSTED_PROXIES needs IP addresses, like 127.0.0.1") from None
            if network.prefixlen == 0:
                raise ValueError("TRUSTED_PROXIES must not trust the whole internet")
        return value

    # ── Derived paths (not env-backed) ────────────────────────────────────────
    @property
    def templates_dir(self) -> Path:
        return Path(__file__).parent / "templates"

    @property
    def active_template_path(self) -> Path:
        return self.templates_dir / self.config_template

    @property
    def upload_path(self) -> Path:
        return Path(self.upload_dir)

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "hide_input_in_errors": True,  # an error message must never show a secret
    }


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance (reads .env once)."""
    return Settings()
