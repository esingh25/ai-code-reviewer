"""FastAPI entry point.

The app is intentionally thin: route modules register their own ``APIRouter``
and are mounted here. Cross-cutting concerns (rate limiting, structured
logging, metrics) are added in Phase 4.
"""

from __future__ import annotations

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from app.api.generate import router as generate_router
from app.api.reviews import router as reviews_router
from app.config import get_settings
from app.db.database import init_db
from app.observability.logging import configure_logging
from app.observability.metrics import render_metrics
from app.observability.ratelimit import limiter
from app.webhooks.github import router as github_webhook_router


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging()

    app = FastAPI(
        title="AI Code Reviewer",
        version="0.1.0",
        description="AI-powered GitHub PR review assistant.",
    )

    # CORS so the Vite dev server (default :5173) can hit the API during
    # local development. Production should front-end and back-end share an
    # origin, so this would normally be more restrictive.
    if settings.app_env == "development":
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
            allow_methods=["GET", "POST"],
            allow_headers=["*"],
        )

    # slowapi attaches its limiter to ``app.state`` and the middleware
    # populates ``request.state`` so the ``@limiter.limit`` decorator works.
    app.state.limiter = limiter
    app.add_middleware(SlowAPIMiddleware)
    app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)

    # Dev convenience: ensure tables exist on startup. Production runs
    # ``alembic upgrade head`` instead — see the ``api`` service in
    # docker-compose.yml.
    if settings.app_env == "development":
        @app.on_event("startup")
        def _ensure_schema() -> None:
            init_db()

    app.include_router(github_webhook_router)
    app.include_router(reviews_router)
    app.include_router(generate_router)

    @app.get("/health", tags=["meta"])
    def health() -> dict:
        return {"status": "ok", "env": settings.app_env}

    @app.get("/metrics", tags=["meta"], include_in_schema=False)
    def metrics() -> Response:
        body, content_type = render_metrics()
        return Response(content=body, media_type=content_type)

    return app


def _rate_limit_handler(request, exc: RateLimitExceeded):
    """Return 429 with a structured body instead of slowapi's default."""

    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=429,
        content={"detail": "rate limit exceeded", "limit": str(exc.detail)},
    )


app = create_app()
