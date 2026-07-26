"""Celery worker definitions.

Why Celery over threading:
* **Reliability** — jobs survive worker crashes via Redis-backed acks.
* **Retries** — built-in exponential backoff for transient GitHub / Anthropic
  failures (rate limits, 5xx).
* **Observability** — Flower / Prometheus exporters give us per-task latency
  histograms without extra wiring.

The webhook handler calls ``run_review.delay(payload)`` and returns 202
immediately. This module runs in the worker process, *not* the API process.
"""

from __future__ import annotations

import asyncio
import time

import anthropic
import httpx
from celery import Celery
from celery.signals import task_failure, worker_process_init

from app.ai.reviewer import review_pr
from app.config import get_settings
from app.db.database import session_scope
from app.db.repository import save_review
from app.github_client.client import GitHubClient
from app.gitlab_client.client import GitLabClient
from app.observability.logging import (
    configure_logging,
    get_logger,
    reset_correlation_id,
    set_correlation_id,
)
from app.observability.metrics import (
    review_failed_total,
    review_processing_seconds,
    review_total,
)

logger = get_logger(__name__)
settings = get_settings()


@worker_process_init.connect
def _configure_worker_logging(**_kwargs) -> None:
    """Each Celery worker process needs its own structlog setup."""

    configure_logging()


@task_failure.connect
def _on_task_failure(sender=None, task_id=None, **_kwargs) -> None:
    """Increment the failure counter only when retries are exhausted.

    ``task_failure`` fires once per *terminal* failure, not on every retry,
    so the metric reflects real lost reviews rather than transient blips.
    """

    if sender is not None and sender.name == "run_review":
        review_failed_total.inc()

celery_app = Celery(
    "ai_code_reviewer",
    broker=settings.redis_url,
    backend=settings.redis_url,
)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    # Acks-late so a crashed worker re-runs the job rather than losing it.
    task_acks_late=True,
    worker_prefetch_multiplier=1,
)


# Transient errors that justify a retry. ``anthropic.APIError`` covers rate
# limits and 5xx; ``httpx.HTTPError`` covers GitHub network blips.
_RETRYABLE = (anthropic.APIError, httpx.HTTPError)


@celery_app.task(
    name="run_review",
    bind=True,
    autoretry_for=_RETRYABLE,
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=3,
)
def run_review(self, payload: dict) -> dict:
    """Run the full review pipeline for one PR event.

    ``payload`` is the dict-serialized :class:`PullRequestEvent`. We don't
    re-validate via Pydantic here — the webhook already did that — but we do
    pull only the fields we need.
    """

    delivery_id = payload.get("delivery_id") or "no-delivery-id"
    repo = payload["repository"]["full_name"]
    pr_number = payload["pull_request"]["number"]
    source = payload.get("source") or "github"

    cid_token = set_correlation_id(delivery_id)
    log = logger.bind(
        repo=repo, pr=pr_number, task_id=self.request.id, source=source
    )
    log.info("review.started")

    start = time.monotonic()
    # GitLab and GitHub clients share the ``collect_pr_context`` /
    # ``post_review`` / ``post_summary_comment`` surface; the worker doesn't
    # need to know which is which beyond construction.
    gh = GitLabClient() if source == "gitlab" else GitHubClient()
    try:
        # The histogram context manager records wall-clock time for the
        # GitHub-fetch + Claude-review portion (the dominant cost).
        with review_processing_seconds.time():
            ctx = gh.collect_pr_context(repo, pr_number)
            # ``review_pr`` is async; wrap it for the sync Celery worker.
            result = asyncio.run(review_pr(ctx))
        processing_ms = int((time.monotonic() - start) * 1000)

        # Persist BEFORE posting comments so a GitHub-posting failure doesn't
        # lose the review — the API endpoint can still serve it from the DB.
        with session_scope() as session:
            review = save_review(
                session, ctx=ctx, result=result, processing_time_ms=processing_ms
            )
            review_id = review.id

        # Best-effort post to GitHub. Don't fail the task if the comments
        # 422 (line moved in a force-push) — the review is still saved.
        try:
            gh.post_review(repo, pr_number, ctx.head_sha, result)
        except httpx.HTTPStatusError as exc:
            log.warning(
                "review.github_post_failed",
                review_id=review_id,
                status_code=exc.response.status_code,
            )
            gh.post_summary_comment(
                repo,
                pr_number,
                "AI review completed but some inline comments could not be "
                "anchored to the current diff (likely because the PR was "
                "force-pushed). See the review record on the dashboard.",
            )

        review_total.labels(severity=result.severity).inc()
        log.info(
            "review.completed",
            review_id=review_id,
            severity=result.severity,
            comments=len(result.comments),
            processing_ms=processing_ms,
        )
        return {
            "review_id": review_id,
            "severity": result.severity,
            "comments": len(result.comments),
            "processing_ms": processing_ms,
        }
    finally:
        gh.close()
        reset_correlation_id(cid_token)
