"""Tests for the /reviews and /feedback HTTP endpoints."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.db.repository import save_review
from app.github_client.client import PRContext
from app.main import app
from app.models.schemas import ParsedDiff, ReviewComment, ReviewResult


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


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
        summary="One critical issue.",
        severity="critical",
        comments=[
            ReviewComment(
                file="app/login.py",
                line=17,
                category="security",
                severity="critical",
                message="hardcoded token",
            )
        ],
        model_version="claude-sonnet-4-6",
    )


def _seed_review() -> int:
    """Insert one review and return its id (and its only comment's id via API)."""

    from app.db.database import session_scope

    with session_scope() as session:
        review = save_review(session, ctx=_ctx(), result=_result(), processing_time_ms=999)
        return review.id


class TestGetReview:
    def test_returns_stored_review(self, client: TestClient) -> None:
        review_id = _seed_review()
        resp = client.get(f"/reviews/{review_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["repo_full_name"] == "octocat/hello-world"
        assert data["severity"] == "critical"
        assert data["model_version"] == "claude-sonnet-4-6"
        assert data["processing_time_ms"] == 999
        assert len(data["comments"]) == 1
        assert data["comments"][0]["file"] == "app/login.py"
        assert data["comments"][0]["id"] > 0

    def test_404_when_missing(self, client: TestClient) -> None:
        resp = client.get("/reviews/9999")
        assert resp.status_code == 404


class TestListReviews:
    def test_filter_by_repo_and_pr(self, client: TestClient) -> None:
        _seed_review()
        resp = client.get("/reviews", params={"repo": "octocat/hello-world", "pr": 42})
        assert resp.status_code == 200
        assert len(resp.json()) == 1

    def test_other_pr_returns_empty(self, client: TestClient) -> None:
        _seed_review()
        resp = client.get("/reviews", params={"repo": "octocat/hello-world", "pr": 99})
        assert resp.status_code == 200
        assert resp.json() == []

    def test_missing_query_params_400s(self, client: TestClient) -> None:
        resp = client.get("/reviews")
        assert resp.status_code == 422  # FastAPI validation error


class TestPostFeedback:
    def test_thumbs_up(self, client: TestClient) -> None:
        review_id = _seed_review()
        # Fetch the review to learn the comment id.
        comment_id = client.get(f"/reviews/{review_id}").json()["comments"][0]["id"]

        resp = client.post(
            "/feedback",
            json={"comment_id": comment_id, "rating": 1, "note": "agree"},
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["comment_id"] == comment_id
        assert body["rating"] == 1

    def test_invalid_rating_400s(self, client: TestClient) -> None:
        review_id = _seed_review()
        comment_id = client.get(f"/reviews/{review_id}").json()["comments"][0]["id"]
        resp = client.post(
            "/feedback", json={"comment_id": comment_id, "rating": 5}
        )
        assert resp.status_code == 400

    def test_missing_comment_404s(self, client: TestClient) -> None:
        resp = client.post(
            "/feedback", json={"comment_id": 999_999, "rating": 1}
        )
        assert resp.status_code == 404
