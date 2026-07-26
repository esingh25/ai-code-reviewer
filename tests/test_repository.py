"""Tests for the repository layer.

In-memory SQLite (configured in conftest) gives us a real-but-fast DB. We
exercise the round trips that the Celery task and the API endpoints rely on.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.repository import (
    get_review_by_id,
    list_reviews_for_pr,
    save_feedback,
    save_review,
)
from app.github_client.client import PRContext
from app.models.schemas import ParsedDiff, ReviewComment, ReviewResult


def _ctx(repo="octocat/hello-world", pr=42, sha="deadbeef") -> PRContext:
    return PRContext(
        repo_full_name=repo,
        pr_number=pr,
        title="Switch login to bcrypt",
        body="",
        base_ref="main",
        head_ref="feature/bcrypt",
        head_sha=sha,
        author_login="octocat",
        diff=ParsedDiff(files=[]),
        recent_commit_messages=[],
        existing_review_comments=[],
    )


def _result(*, severity="major", n_comments=2) -> ReviewResult:
    comments = [
        ReviewComment(
            file=f"app/file{i}.py",
            line=10 + i,
            category="security",
            severity="major",
            message=f"issue {i}",
            suggestion=None,
        )
        for i in range(n_comments)
    ]
    return ReviewResult(
        summary="Found issues.",
        severity=severity,
        comments=comments,
        model_version="claude-sonnet-4-6",
    )


class TestSaveAndGetReview:
    def test_round_trip_review_and_comments(self, db_session) -> None:
        review = save_review(
            db_session, ctx=_ctx(), result=_result(), processing_time_ms=1234
        )
        db_session.commit()

        fetched = get_review_by_id(db_session, review.id)
        assert fetched is not None
        assert fetched.repo_full_name == "octocat/hello-world"
        assert fetched.pr_number == 42
        assert fetched.severity == "major"
        assert fetched.model_version == "claude-sonnet-4-6"
        assert fetched.processing_time_ms == 1234
        assert len(fetched.comments) == 2

    def test_get_review_returns_none_when_missing(self, db_session) -> None:
        assert get_review_by_id(db_session, 9999) is None

    def test_review_with_no_comments_is_valid(self, db_session) -> None:
        review = save_review(
            db_session,
            ctx=_ctx(),
            result=_result(severity="pass", n_comments=0),
            processing_time_ms=42,
        )
        db_session.commit()
        fetched = get_review_by_id(db_session, review.id)
        assert fetched is not None
        assert fetched.comments == []


class TestListReviewsForPR:
    def test_newest_first(self, db_session) -> None:
        a = save_review(
            db_session, ctx=_ctx(sha="aaa"), result=_result(), processing_time_ms=10
        )
        b = save_review(
            db_session, ctx=_ctx(sha="bbb"), result=_result(), processing_time_ms=20
        )
        # Set distinct timestamps explicitly: back-to-back ``datetime.utcnow()``
        # calls can collide within the OS clock resolution (~15 ms on Windows),
        # which would make the ORDER BY a tie and this test flaky.
        a.created_at = datetime(2026, 1, 1, 12, 0, 0)
        b.created_at = datetime(2026, 1, 1, 12, 0, 1)
        db_session.commit()

        rows = list_reviews_for_pr(db_session, "octocat/hello-world", 42)
        assert [r.id for r in rows] == [b.id, a.id]

    def test_other_pr_not_returned(self, db_session) -> None:
        save_review(
            db_session, ctx=_ctx(pr=1), result=_result(), processing_time_ms=10
        )
        db_session.commit()
        rows = list_reviews_for_pr(db_session, "octocat/hello-world", 99)
        assert rows == []


class TestSaveFeedback:
    def test_records_thumbs_up(self, db_session) -> None:
        review = save_review(
            db_session, ctx=_ctx(), result=_result(), processing_time_ms=10
        )
        db_session.commit()
        comment = review.comments[0]

        fb = save_feedback(
            db_session, comment_id=comment.id, rating=1, note="agree"
        )
        db_session.commit()
        assert fb.id is not None
        assert fb.rating == 1
        assert fb.note == "agree"

    def test_nonexistent_comment_violates_fk(self, db_session) -> None:
        # FK error can surface on flush or on commit depending on the
        # backend; either way it must NOT silently insert a dangling row.
        with pytest.raises(IntegrityError):
            save_feedback(db_session, comment_id=999_999, rating=-1, note=None)
            db_session.commit()
