"""Shared pytest fixtures for Twiggy Genie."""

import os
from collections.abc import Generator
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

# Use TEST_DATABASE_URL if provided (e.g., Postgres in CI), else an isolated test SQLite DB.
_TEST_DB_PATH = Path(__file__).resolve().parent / ".test_twiggy.db"
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB_PATH}")
os.environ.setdefault("COOKIE_SECURE", "false")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-pytest-only")

from alembic import command
from alembic.config import Config

from backend.config import PROJECT_ROOT, get_settings
from backend.db import get_engine, get_session_factory
from backend.main import create_app
from backend.security import rate_limiter
from backend.seed import seed_database


@pytest.fixture(scope="session", autouse=True)
def setup_test_database() -> Generator[None, None, None]:
    """Run Alembic migrations once and seed the dataset."""
    get_settings.cache_clear()
    db_url = get_settings().database_url
    if db_url.startswith("sqlite:///") and _TEST_DB_PATH.exists():
        _TEST_DB_PATH.unlink()

    alembic_cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")

    SessionLocal = get_session_factory(get_engine())
    with SessionLocal() as db:
        seed_database(db)

    yield

    engine = get_engine()
    engine.dispose()
    if db_url.startswith("sqlite:///") and _TEST_DB_PATH.exists():
        _TEST_DB_PATH.unlink()


@pytest.fixture()
def db_session() -> Generator[Session, None, None]:
    SessionLocal = get_session_factory(get_engine())
    with SessionLocal() as db:
        yield db


@pytest.fixture()
def client() -> Generator[TestClient, None, None]:
    rate_limiter.reset()
    app = create_app()
    with TestClient(app) as c:
        yield c
