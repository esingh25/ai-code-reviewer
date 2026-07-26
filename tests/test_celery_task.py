"""Tests for the Celery review task.

We exercise the task function body directly (no broker) and mock the
external boundaries: ``GitHubClient`` and the async ``review_pr`` call.
The repository + persistence path is real against the in-memory SQLite
configured in :mod:`conftest`.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import httpx
import pytest

from app.github_client.client import PRContext
from app.models.schemas import ParsedDiff, ReviewComment, ReviewResult


def _ctx() -> PRContext:
    return PRContext(
        repo_full_name="octocat/hello-world",
        pr_number=42,
        title="Switch login to bcrypt",
        body="",
        base_ref="main",
        head_ref="feature/bcrypt",
        head_sha="deadbeef",
        author_login="octocat",
        diff=ParsedDiff(files=[]),
        recent_commit_messages=[],
        existing_review_comments=[],
    )


def _result() -> ReviewResult:
    return ReviewResult(
        summary="One critical.",
        severity="critical",
        comments=[
            ReviewComment(
                file="app/x.py",
                line=10,
                category="security",
                severity="critical",
                message="bad",
            )
        ],
        model_version="claude-sonnet-4-6",
    )


def _payload() -> dict:
    return {
        "action": "opened",
        "repository": {
            "full_name": "octocat/hello-world",
            "name": "hello-world",
            "private": False,
        },
        "pull_request": {
            "number": 42,
            "title": "Switch login to bcrypt",
            "body": "",
            "head_sha": "deadbeef",
            "base_ref": "main",
            "head_ref": "feature/bcrypt",
            "user_login": "octocat",
        },
        "delivery_id": "test-delivery",
    }


@pytest.fixture
def patched_task(monkeypatch):
    """Patch the GitHubClient + reviewer used inside the task."""

    from app.tasks import celery_tasks

    fake_gh = MagicMock()
    fake_gh.collect_pr_context.return_value = _ctx()
    fake_gh.post_review.return_value = {"id": 1}
    fake_gh.post_summary_comment.return_value = {"id": 2}
    fake_gh.close.return_value = None

    monkeypatch.setattr(celery_tasks, "GitHubClient", lambda: fake_gh)

    async def fake_review_pr(_ctx_):
        return _result()

    monkeypatch.setattr(celery_tasks, "review_pr", fake_review_pr)
    return fake_gh


class TestRunReview:
    def test_happy_path_persists_and_posts(self, patched_task) -> None:
        from app.db.database import session_scope
        from app.db.repository import get_review_by_id
        from app.tasks.celery_tasks import run_review

        result = run_review.run(_payload())
        assert result["severity"] == "critical"
        assert result["comments"] == 1
        assert result["processing_ms"] >= 0
        assert isinstance(result["review_id"], int)

        with session_scope() as session:
            row = get_review_by_id(session, result["review_id"])
            assert row is not None
            assert row.severity == "critical"
            assert len(row.comments) == 1

        patched_task.post_review.assert_called_once()
        patched_task.post_summary_comment.assert_not_called()

    def test_post_review_failure_does_not_lose_review(
        self, patched_task, monkeypatch
    ) -> None:
        """If GitHub rejects the inline comments (e.g. force-pushed away),
        the review still lands in the DB and we fall back to a top-level
        summary comment."""

        from app.db.database import session_scope
        from app.db.repository import get_review_by_id
        from app.tasks.celery_tasks import run_review

        def fail_post(*_a, **_kw):
            raise httpx.HTTPStatusError(
                "422", request=httpx.Request("POST", "http://x"),
                response=httpx.Response(422)
            )

        patched_task.post_review.side_effect = fail_post

        result = run_review.run(_payload())
        # Review persisted despite the GitHub failure.
        with session_scope() as session:
            row = get_review_by_id(session, result["review_id"])
            assert row is not None
        # Fallback path was invoked.
        patched_task.post_summary_comment.assert_called_once()
