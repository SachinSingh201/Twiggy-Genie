"""SQLAlchemy engine and session management."""

from collections.abc import Generator
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from backend.config import get_settings

Base = declarative_base()

_engine_cache: dict[str, object] = {}


def build_engine(database_url: str | None = None):
    """Create a SQLAlchemy engine configured for Postgres or SQLite."""
    url = database_url or get_settings().database_url
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    return create_engine(url, pool_pre_ping=True, connect_args=connect_args)


def get_engine():
    url = get_settings().database_url
    if url not in _engine_cache:
        _engine_cache[url] = build_engine(url)
    return _engine_cache[url]


def get_session_factory(engine=None):
    target = engine or get_engine()
    return sessionmaker(bind=target, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a scoped SQLAlchemy session."""
    SessionLocal = get_session_factory()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
