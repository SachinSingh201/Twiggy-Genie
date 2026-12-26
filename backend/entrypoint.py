"""Production startup entrypoint: run migrations, idempotent seed, then serve Uvicorn."""

import os
import uvicorn
from alembic import command
from alembic.config import Config

from backend.config import PROJECT_ROOT, get_settings
from backend.db import get_engine, get_session_factory
from backend.seed import seed_database


def main() -> None:
    settings = get_settings()
    if settings.cookie_secure and settings.secret_key.startswith("dev-only"):
        print("WARNING: COOKIE_SECURE=true with default dev SECRET_KEY; set a strong SECRET_KEY in production.")
    alembic_cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", settings.database_url)
    command.upgrade(alembic_cfg, "head")

    SessionLocal = get_session_factory(get_engine())
    with SessionLocal() as db:
        r_count, d_count = seed_database(db)
        print(f"Database ready: {r_count} restaurants, {d_count} dishes.")

    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(
        "backend.main:app",
        host="0.0.0.0",
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
