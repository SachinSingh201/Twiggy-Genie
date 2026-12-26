"""Application configuration loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Typed runtime configuration."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/twiggy_genie"
    secret_key: str = "dev-only-insecure-secret-change-in-prod"
    cookie_secure: bool = True
    cors_origins: str = "http://localhost:8000,http://localhost:5173"
    mcp_allowed_origins: str = "http://localhost:8000,http://localhost:5173,http://localhost:6274"
    eval_rate_limit_per_min: int = 120
    auth_rate_limit_per_min: int = 30
    chat_rate_limit_per_min: int = 20

    llm_provider: str = "gemini"
    llm_model: str = "gemini-3.5-flash-lite"
    gemini_api_key: str = ""
    groq_api_key: str = ""

    @field_validator("secret_key", "gemini_api_key", "groq_api_key", mode="before")
    @classmethod
    def strip_surrounding_quotes(cls, v: str) -> str:
        if isinstance(v, str):
            s = v.strip()
            if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
                return s[1:-1].strip()
            return s
        return v

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_postgres_driver(cls, v: str) -> str:
        """Sanitize pasted quotes/prefixes and ensure Postgres URLs use psycopg v3."""
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("DATABASE_URL="):
                s = s[len("DATABASE_URL=") :].strip()
            if s.startswith("psql "):
                s = s[len("psql ") :].strip()
            if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
                s = s[1:-1].strip()
            if s.startswith("postgres://"):
                return "postgresql+psycopg://" + s[len("postgres://") :]
            if s.startswith("postgresql://"):
                return "postgresql+psycopg://" + s[len("postgresql://") :]
            return s
        return v

    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def mcp_origin_list(self) -> list[str]:
        return [o.strip() for o in self.mcp_allowed_origins.split(",") if o.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
