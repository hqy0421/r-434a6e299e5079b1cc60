"""Engine and session plumbing.

SQLite is the zero-setup default; any other SQLAlchemy URL (PostgreSQL in
particular) works without code changes.

The scheduler writes check results from worker threads while requests read, so
SQLite runs in WAL mode with a busy timeout rather than failing on contention.
"""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings

_is_sqlite = settings.database_url.startswith("sqlite")

engine: Engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False, "timeout": 15} if _is_sqlite else {},
    pool_pre_ping=not _is_sqlite,
    future=True,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record) -> None:  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.close()


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    from app import models  # noqa: F401  (registers mappers)
    from app.db.base import Base

    Base.metadata.create_all(bind=engine)
    ensure_monitor_routing_columns(engine)


def ensure_monitor_routing_columns(bind: Engine) -> None:
    """Add the per-monitor alert-routing columns to an existing database.

    ``create_all`` creates new tables but never alters an existing one, and the
    project ships no Alembic migrations. These two columns are additive and
    nullable, so a plain ``ALTER TABLE … ADD COLUMN`` upgrades an older
    database in place on both SQLite and PostgreSQL. On a fresh database the
    columns already exist and this is a no-op.

    SQLite has no ``ADD COLUMN IF NOT EXISTS`` and two processes may boot
    together, so a duplicate-column error is tolerated and re-checked rather
    than failed.
    """
    missing = {
        "notify_down_channel_ids",
        "notify_recovered_channel_ids",
    } - {column["name"] for column in inspect(bind).get_columns("monitors")}
    if not missing:
        return

    for name in sorted(missing):
        try:
            with bind.begin() as connection:
                connection.execute(text(f"ALTER TABLE monitors ADD COLUMN {name} JSON"))
        except OperationalError:
            # Lost the race to another process starting at the same time.
            if name not in {c["name"] for c in inspect(bind).get_columns("monitors")}:
                raise
