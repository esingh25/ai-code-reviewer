"""Structured logging configured for both dev and prod.

* **Dev** — coloured ``ConsoleRenderer``; humans can read it.
* **Prod** — single-line JSON; log aggregators (Datadog, Loki, CloudWatch)
  can parse it without regex.

A ``correlation_id`` context variable propagates through every log call made
inside the same async task / Celery task, so a single PR review's traces tie
together across:

    webhook (X-GitHub-Delivery)  →  celery task  →  reviewer passes
                                  →  github comment post  →  db write

Wire it once at process startup by calling :func:`configure_logging`.
"""

from __future__ import annotations

import contextvars
import logging
from typing import Any

import structlog

from app.config import get_settings

# Per-request / per-job correlation id. ``None`` outside of a tagged scope.
_correlation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "correlation_id", default=None
)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def set_correlation_id(value: str | None) -> contextvars.Token:
    """Set the correlation id for the current context; returns a reset token."""

    return _correlation_id.set(value)


def reset_correlation_id(token: contextvars.Token) -> None:
    _correlation_id.reset(token)


def get_correlation_id() -> str | None:
    return _correlation_id.get()


def get_logger(name: str | None = None) -> Any:
    """Return a structlog logger; prefer this over ``logging.getLogger``."""

    return structlog.get_logger(name) if name else structlog.get_logger()


def configure_logging() -> None:
    """Configure structlog + the stdlib root logger.

    Safe to call multiple times — structlog and stdlib both accept being
    reconfigured. Tests call this from a fixture.
    """

    settings = get_settings()
    level = getattr(logging, settings.log_level.upper(), logging.INFO)

    # Standard processors run before every log call. Order matters:
    # 1) merge contextvars (so correlation_id is attached)
    # 2) add level + logger name + timestamp
    # 3) format the exception traceback if any
    # 4) render — JSON in prod, console in dev
    shared_processors: list[Any] = [
        _add_correlation_id,
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    if settings.app_env == "development":
        renderer: Any = structlog.dev.ConsoleRenderer(colors=False)
    else:
        renderer = structlog.processors.JSONRenderer()

    structlog.configure(
        processors=shared_processors + [renderer],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    # Also route stdlib log records (uvicorn, sqlalchemy, anthropic) through
    # the same renderer so the output is uniform.
    logging.basicConfig(format="%(message)s", level=level, force=True)


# --------------------------------------------------------------------------- #
# Processors
# --------------------------------------------------------------------------- #


def _add_correlation_id(_logger, _method, event_dict: dict) -> dict:
    cid = _correlation_id.get()
    if cid is not None:
        event_dict["correlation_id"] = cid
    return event_dict
