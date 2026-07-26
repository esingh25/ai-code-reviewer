"""Shared pytest fixtures.

We populate the environment variables Settings requires BEFORE any app module
is imported so ``get_settings()`` succeeds even when the developer hasn't put
a real ``.env`` in place.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

# Set required env vars early. Pytest collects this file before test modules,
# so by the time `from app...` runs in a test, Settings can be instantiated.
os.environ.setdefault("GITHUB_WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("GITHUB_TOKEN", "test-token")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-anthropic")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

FIXTURE_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture
def sample_diff_text() -> str:
    return (FIXTURE_DIR / "sample_diff.diff").read_text(encoding="utf-8")


@pytest.fixture
def pr_opened_payload() -> dict:
    return json.loads((FIXTURE_DIR / "pr_opened_payload.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _reset_db():
    """Give every test a fresh in-memory SQLite database.

    The engine is process-singleton; we tear it down and recreate the schema
    on each test so persistence tests can't bleed state into each other.
    """

    from app.db.database import init_db, reset_engine_for_tests

    reset_engine_for_tests()
    init_db()
    yield
    reset_engine_for_tests()


@pytest.fixture
def db_session():
    """Yield a SQLAlchemy session bound to the test's fresh DB."""

    from app.db.database import get_sessionmaker

    session = get_sessionmaker()()
    try:
        yield session
    finally:
        session.close()
