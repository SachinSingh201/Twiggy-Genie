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

    llm_provider: str = "gemini"
    llm_model: str = "gemini-3.5-flash-lite"
    gemini_api_key: str = ""
    groq_api_key: str = ""

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_postgres_driver(cls, v: str) -> str:
        """Ensure Neon/Render postgres:// or postgresql:// URLs use psycopg v3."""
        if isinstance(v, str):
            if v.startswith("postgres://"):
                return "postgresql+psycopg://" + v[len("postgres://") :]
            if v.startswith("postgresql://"):
                return "postgresql+psycopg://" + v[len("postgresql://") :]
        return v

    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def mcp_origin_list(self) -> list[str]:
        return [o.strip() for o in self.mcp_allowed_origins.split(",") if o.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
