"""Persistence helpers for reviews and feedback.

Thin functions over the ORM models — every call expects a Session passed in
so callers (Celery worker, FastAPI handlers) own transaction boundaries. No
session is opened or committed inside this module.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.db.models import Feedback, PRReview, ReviewComment
from app.github_client.client import PRContext
from app.models.schemas import ReviewResult


def save_review(
    session: Session,
    *,
    ctx: PRContext,
    result: ReviewResult,
    processing_time_ms: int | None,
) -> PRReview:
    """Insert a completed review and its comments. Returns the persisted row."""

    review = PRReview(
        repo_full_name=ctx.repo_full_name,
        pr_number=ctx.pr_number,
        head_sha=ctx.head_sha,
        summary=result.summary,
        severity=result.severity,
        model_version=result.model_version or "unknown",
        processing_time_ms=processing_time_ms,
    )
    review.comments = [
        ReviewComment(
            file=c.file,
            line=c.line,
            category=c.category,
            severity=c.severity,
            message=c.message,
            suggestion=c.suggestion,
        )
        for c in result.comments
    ]
    session.add(review)
    session.flush()  # populate review.id without committing
    return review


def get_review_by_id(session: Session, review_id: int) -> PRReview | None:
    stmt = (
        select(PRReview)
        .where(PRReview.id == review_id)
        .options(selectinload(PRReview.comments))
    )
    return session.execute(stmt).scalar_one_or_none()


def list_reviews_for_pr(
    session: Session, repo_full_name: str, pr_number: int
) -> Sequence[PRReview]:
    """Newest-first list of every review we've stored for one PR."""

    stmt = (
        select(PRReview)
        .where(PRReview.repo_full_name == repo_full_name)
        .where(PRReview.pr_number == pr_number)
        .options(selectinload(PRReview.comments))
        .order_by(PRReview.created_at.desc())
    )
    return session.execute(stmt).scalars().all()


def list_reviews_for_repo(
    session: Session, repo_full_name: str, *, limit: int = 50
) -> Sequence[PRReview]:
    """Newest-first list of reviews across all PRs in a repo."""

    stmt = (
        select(PRReview)
        .where(PRReview.repo_full_name == repo_full_name)
        .options(selectinload(PRReview.comments))
        .order_by(PRReview.created_at.desc())
        .limit(limit)
    )
    return session.execute(stmt).scalars().all()


def list_known_repos(session: Session) -> list[tuple[str, int, datetime]]:
    """Distinct repos we have at least one review for, with counts.

    Returns ``(repo_full_name, review_count, last_reviewed_at)`` rows,
    sorted by most-recently-active. The dashboard uses this for its
    repo-selector dropdown.
    """

    stmt = (
        select(
            PRReview.repo_full_name,
            func.count(PRReview.id).label("review_count"),
            func.max(PRReview.created_at).label("last_reviewed_at"),
        )
        .group_by(PRReview.repo_full_name)
        .order_by(func.max(PRReview.created_at).desc())
    )
    return [tuple(row) for row in session.execute(stmt).all()]


def severity_counts_by_day(
    session: Session, repo_full_name: str, *, days: int
) -> dict[str, dict[str, int]]:
    """Per-day severity histogram for one repo over the last ``days`` days.

    Result shape: ``{ "2026-06-13": {"critical": 0, "major": 2, ...}, ... }``.
    We bucket on ``created_at`` (UTC) — the dashboard renders this as the
    "severity over time" trend line.
    """

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    # SQLite's date() and Postgres's CAST AS DATE both yield YYYY-MM-DD;
    # ``func.date`` is the portable alias.
    day_col = func.date(PRReview.created_at).label("day")
    stmt = (
        select(day_col, PRReview.severity, func.count(PRReview.id))
        .where(PRReview.repo_full_name == repo_full_name)
        .where(PRReview.created_at >= cutoff)
        .group_by(day_col, PRReview.severity)
    )
    out: dict[str, dict[str, int]] = {}
    for day, severity, count in session.execute(stmt).all():
        out.setdefault(str(day), {})[severity] = count
    return out


def category_counts(session: Session, repo_full_name: str) -> dict[str, int]:
    """Count of review comments per category across all reviews for a repo."""

    stmt = (
        select(ReviewComment.category, func.count(ReviewComment.id))
        .join(PRReview, ReviewComment.review_id == PRReview.id)
        .where(PRReview.repo_full_name == repo_full_name)
        .group_by(ReviewComment.category)
    )
    return {category: count for category, count in session.execute(stmt).all()}


def count_reviews_for_repo_since(
    session: Session, repo_full_name: str, *, days: int
) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    stmt = (
        select(func.count(PRReview.id))
        .where(PRReview.repo_full_name == repo_full_name)
        .where(PRReview.created_at >= cutoff)
    )
    return int(session.execute(stmt).scalar_one())


def save_feedback(
    session: Session, *, comment_id: int, rating: int, note: str | None
) -> Feedback:
    """Record a thumbs-up / thumbs-down on one review comment.

    Caller is responsible for verifying the comment exists; we let the FK
    constraint surface "no such comment" as an IntegrityError on commit so
    the endpoint can map it to a 404.
    """

    fb = Feedback(comment_id=comment_id, rating=rating, note=note)
    session.add(fb)
    session.flush()
    return fb
