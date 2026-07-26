"""SQLAlchemy engine + session factory.

Why sync SQLAlchemy: Celery workers are sync, so a sync session keeps the
worker code straightforward. The FastAPI endpoints that need read access call
into the same factory inside ``starlette.concurrency.run_in_threadpool`` to
avoid an async/sync split.

The engine is created lazily so tests can override ``DATABASE_URL`` (via
``conftest.py``) before the first call, and swap in a ``StaticPool``-backed
in-memory SQLite for isolation.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import get_settings


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    """Return a process-wide singleton engine, building it on first use."""

    global _engine
    if _engine is None:
        settings = get_settings()
        kwargs: dict = {"pool_pre_ping": True, "future": True}
        # SQLite (used by tests) is single-threaded by default; relax that so
        # the FastAPI testclient + threadpool can share the connection. For
        # in-memory SQLite, use StaticPool so every connection sees the same
        # database — otherwise each connection gets its own empty DB.
        if settings.database_url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
            if ":memory:" in settings.database_url:
                kwargs["poolclass"] = StaticPool
        _engine = create_engine(settings.database_url, **kwargs)

        # SQLite ignores foreign-key constraints unless we ask for them.
        # Without this, the Feedback -> ReviewComment FK never trips
        # IntegrityError in tests and our 404 path for missing comments
        # silently writes a dangling row.
        if settings.database_url.startswith("sqlite"):

            @event.listens_for(_engine, "connect")
            def _enable_sqlite_fks(dbapi_conn, _record):  # noqa: ANN001
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

    return _engine


def get_sessionmaker() -> sessionmaker[Session]:
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(
            bind=get_engine(), autoflush=False, autocommit=False, future=True
        )
    return _SessionLocal


@contextmanager
def session_scope() -> Iterator[Session]:
    """Yield a session that commits on success and rolls back on error.

    Use this in Celery tasks and one-shot scripts. FastAPI dependencies have
    their own ``Depends(get_db)`` helper below.
    """

    session = get_sessionmaker()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI dependency: yields a session, closes it after the response."""

    session = get_sessionmaker()()
    try:
        yield session
    finally:
        session.close()


def init_db() -> None:
    """Create all tables if they don't exist (dev / test convenience).

    Production should use ``alembic upgrade head`` instead — see
    :file:`alembic/` and :file:`alembic.ini`.
    """

    # Import to ensure ORM models register with Base before create_all.
    from app.db import models  # noqa: F401

    Base.metadata.create_all(bind=get_engine())


def reset_engine_for_tests() -> None:
    """Drop the cached engine/sessionmaker so a test can rebuild with overrides."""

    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None
