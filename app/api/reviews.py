"""Read-side endpoints for reviews and the write endpoint for feedback.

These routes are sync because the underlying SQLAlchemy session is sync.
FastAPI will run sync handlers in a threadpool automatically, so we don't
need ``run_in_threadpool`` boilerplate.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.repository import (
    category_counts,
    count_reviews_for_repo_since,
    get_review_by_id,
    list_known_repos,
    list_reviews_for_pr,
    list_reviews_for_repo,
    save_feedback,
    severity_counts_by_day,
)
from app.models.schemas import (
    CategoryCount,
    DailySeverityCounts,
    FeedbackCreate,
    FeedbackStored,
    ReReviewRequest,
    ReReviewResponse,
    RepoStat,
    RepoStats,
    StoredReview,
    StoredReviewComment,
)

router = APIRouter(tags=["reviews"])


@router.get("/reviews/{review_id}", response_model=StoredReview)
def get_review(review_id: int, db: Session = Depends(get_db)) -> StoredReview:
    """Fetch a single stored review by its database id."""

    row = get_review_by_id(db, review_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="review not found")
    return _to_stored_review(row)


@router.get("/reviews", response_model=list[StoredReview])
def list_reviews(
    repo: str = Query(..., description="owner/repo"),
    pr: int | None = Query(default=None, description="pull request number (omit for repo-wide)"),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> list[StoredReview]:
    """List reviews, newest first.

    With ``pr`` set: every review for that single PR.
    Without ``pr``: every review for the repo, capped by ``limit``.
    """

    if pr is not None:
        rows = list_reviews_for_pr(db, repo, pr)
    else:
        rows = list_reviews_for_repo(db, repo, limit=limit)
    return [_to_stored_review(r) for r in rows]


@router.get("/repos", response_model=list[RepoStat])
def list_repos(db: Session = Depends(get_db)) -> list[RepoStat]:
    """List repos with at least one stored review (most recent first).

    Used by the dashboard's repo-selector dropdown.
    """

    return [
        RepoStat(repo_full_name=name, review_count=count, last_reviewed_at=last)
        for name, count, last in list_known_repos(db)
    ]


@router.get("/stats", response_model=RepoStats)
def get_repo_stats(
    repo: str = Query(..., description="owner/repo"),
    days: int = Query(default=30, ge=1, le=365),
    db: Session = Depends(get_db),
) -> RepoStats:
    """Bundled stats for the dashboard: severity-over-time + category mix.

    One round-trip per dashboard load. We fill missing days with zeros so
    the chart renders a continuous timeline rather than a sparse one.
    """

    raw_by_day = severity_counts_by_day(db, repo, days=days)
    raw_by_cat = category_counts(db, repo)
    total = count_reviews_for_repo_since(db, repo, days=days)

    by_day = _fill_day_gaps(raw_by_day, days=days)
    by_category = [
        CategoryCount(category=cat, count=count)
        for cat, count in sorted(raw_by_cat.items(), key=lambda kv: -kv[1])
    ]
    return RepoStats(
        repo_full_name=repo,
        window_days=days,
        total_reviews=total,
        by_day=by_day,
        by_category=by_category,
    )


@router.post(
    "/reviews/rerun",
    response_model=ReReviewResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def rerun_review(payload: ReReviewRequest) -> ReReviewResponse:
    """Re-queue a review for an existing PR.

    Useful after the author pushes new commits and wants a fresh look without
    waiting for the GitHub webhook (e.g. if the webhook was misconfigured, or
    if the original review's inline comments got force-pushed away).

    The worker re-fetches the current PR state, so this call doesn't need
    any data beyond ``repo_full_name`` and ``pr_number``.
    """

    import uuid

    # Lazy-import the Celery task for the same reason the webhook does:
    # tests should not have to spin up a broker.
    from app.tasks.celery_tasks import run_review

    delivery_id = f"rerun-{uuid.uuid4().hex[:12]}"
    # The worker just needs ``repository.full_name`` and ``pull_request.number``;
    # everything else it fetches via the GitHub API. ``action`` is purely
    # informational in the logs.
    queue_payload = {
        "action": "rerun_requested",
        "repository": {
            "full_name": payload.repo_full_name,
            "name": payload.repo_full_name.split("/", 1)[-1],
            "private": False,
        },
        "pull_request": {
            "number": payload.pr_number,
            "title": "",
            "body": None,
            "head_sha": "",
            "base_ref": "",
            "head_ref": "",
            "user_login": "",
        },
        "delivery_id": delivery_id,
    }

    task = run_review.delay(queue_payload)
    return ReReviewResponse(
        status="queued",
        task_id=task.id,
        repo_full_name=payload.repo_full_name,
        pr_number=payload.pr_number,
    )


@router.post(
    "/feedback",
    response_model=FeedbackStored,
    status_code=status.HTTP_201_CREATED,
)
def post_feedback(
    payload: FeedbackCreate, db: Session = Depends(get_db)
) -> FeedbackStored:
    """Record a thumbs up / thumbs down on a single review comment."""

    if payload.rating not in (-1, 1):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="rating must be -1 or +1"
        )

    try:
        fb = save_feedback(
            db, comment_id=payload.comment_id, rating=payload.rating, note=payload.note
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail="comment_id does not exist"
        )

    return FeedbackStored(
        id=fb.id,
        comment_id=fb.comment_id,
        rating=fb.rating,
        created_at=fb.created_at,
    )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _fill_day_gaps(
    raw: dict[str, dict[str, int]], *, days: int
) -> list[DailySeverityCounts]:
    """Return ``days`` consecutive DailySeverityCounts ending today (UTC).

    Days the DB had no reviews for are emitted with all-zero counts so the
    front-end chart can draw a continuous x-axis. The ``pass`` (Pydantic
    field alias) gets the matching ``passed`` argument here.
    """

    today: date = datetime.now(timezone.utc).date()
    out: list[DailySeverityCounts] = []
    for offset in range(days - 1, -1, -1):
        d = today - timedelta(days=offset)
        key = d.isoformat()
        counts = raw.get(key, {})
        out.append(
            DailySeverityCounts(
                date=key,
                critical=counts.get("critical", 0),
                major=counts.get("major", 0),
                minor=counts.get("minor", 0),
                passed=counts.get("pass", 0),
            )
        )
    return out


def _to_stored_review(row) -> StoredReview:
    """Map a :class:`PRReview` ORM row to its API response model."""

    return StoredReview(
        id=row.id,
        repo_full_name=row.repo_full_name,
        pr_number=row.pr_number,
        head_sha=row.head_sha,
        summary=row.summary,
        severity=row.severity,
        model_version=row.model_version,
        processing_time_ms=row.processing_time_ms,
        created_at=row.created_at,
        comments=[
            StoredReviewComment(
                id=c.id,
                file=c.file,
                line=c.line,
                category=c.category,
                severity=c.severity,
                message=c.message,
                suggestion=c.suggestion,
            )
            for c in row.comments
        ],
    )
