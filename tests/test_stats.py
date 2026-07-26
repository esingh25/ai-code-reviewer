"""Tests for the dashboard stats endpoints: /repos, /stats, repo-wide /reviews."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.db.repository import save_review
from app.github_client.client import PRContext
from app.main import app
from app.models.schemas import ParsedDiff, ReviewComment, ReviewResult


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _ctx(repo: str, pr: int) -> PRContext:
    return PRContext(
        repo_full_name=repo,
        pr_number=pr,
        title="x",
        body="",
        base_ref="main",
        head_ref="f",
        head_sha=f"sha{pr}",
        author_login="ekams25",
        diff=ParsedDiff(files=[]),
        recent_commit_messages=[],
        existing_review_comments=[],
    )


def _result(severity: str, *, comments: list[tuple[str, int]] = ()) -> ReviewResult:
    return ReviewResult(
        summary="x",
        severity=severity,
        comments=[
            ReviewComment(
                file="a.py",
                line=10,
                category=category,
                severity="major" if severity == "pass" else severity,
                message="m",
            )
            for category, _ in comments
        ],
        model_version="claude-sonnet-4-6",
    )


def _seed(repo: str, pr: int, severity: str, *, days_ago: int = 0,
          categories: list[str] = ()) -> int:
    """Insert a review backdated by ``days_ago``."""

    from app.db.database import session_scope

    with session_scope() as session:
        review = save_review(
            session,
            ctx=_ctx(repo, pr),
            result=_result(severity, comments=[(c, 0) for c in categories]),
            processing_time_ms=100,
        )
        if days_ago:
            review.created_at = datetime.now(timezone.utc) - timedelta(days=days_ago)
            session.flush()
        return review.id


class TestListRepos:
    def test_returns_repos_with_counts(self, client: TestClient) -> None:
        _seed("a/b", 1, "minor")
        _seed("a/b", 2, "major")
        _seed("c/d", 1, "critical")

        resp = client.get("/repos")
        assert resp.status_code == 200
        rows = {r["repo_full_name"]: r for r in resp.json()}
        assert rows["a/b"]["review_count"] == 2
        assert rows["c/d"]["review_count"] == 1

    def test_empty_db_returns_empty_list(self, client: TestClient) -> None:
        resp = client.get("/repos")
        assert resp.status_code == 200
        assert resp.json() == []


class TestRepoWideReviewList:
    def test_returns_all_prs_for_repo(self, client: TestClient) -> None:
        _seed("a/b", 1, "minor")
        _seed("a/b", 2, "major")
        _seed("c/d", 1, "critical")

        resp = client.get("/reviews", params={"repo": "a/b"})
        assert resp.status_code == 200
        assert len(resp.json()) == 2

    def test_limit_caps_results(self, client: TestClient) -> None:
        for i in range(5):
            _seed("a/b", i, "minor")
        resp = client.get("/reviews", params={"repo": "a/b", "limit": 2})
        assert len(resp.json()) == 2

    def test_specific_pr_still_filters(self, client: TestClient) -> None:
        _seed("a/b", 1, "minor")
        _seed("a/b", 2, "major")
        resp = client.get("/reviews", params={"repo": "a/b", "pr": 1})
        assert len(resp.json()) == 1


class TestRepoStats:
    def test_returns_window_with_zero_filled_days(self, client: TestClient) -> None:
        _seed("a/b", 1, "critical")
        resp = client.get("/stats", params={"repo": "a/b", "days": 7})
        assert resp.status_code == 200
        body = resp.json()
        assert body["repo_full_name"] == "a/b"
        assert body["window_days"] == 7
        assert len(body["by_day"]) == 7  # zero-filled
        assert body["total_reviews"] == 1
        # Today's bucket should have the critical count.
        today_bucket = body["by_day"][-1]
        assert today_bucket["critical"] == 1

    def test_category_breakdown_sorted_desc(self, client: TestClient) -> None:
        _seed("a/b", 1, "minor", categories=["security", "security", "quality"])
        _seed("a/b", 2, "minor", categories=["quality", "quality"])
        resp = client.get("/stats", params={"repo": "a/b"})
        cats = resp.json()["by_category"]
        # Sorted by count desc: quality(3), security(2)
        assert cats[0]["category"] == "quality"
        assert cats[0]["count"] == 3
        assert cats[1]["category"] == "security"
        assert cats[1]["count"] == 2

    def test_excludes_reviews_outside_window(self, client: TestClient) -> None:
        _seed("a/b", 1, "critical", days_ago=60)  # too old
        _seed("a/b", 2, "major")
        resp = client.get("/stats", params={"repo": "a/b", "days": 14})
        body = resp.json()
        assert body["total_reviews"] == 1  # only the recent one

    def test_unknown_repo_returns_empty_window(self, client: TestClient) -> None:
        resp = client.get("/stats", params={"repo": "does/not-exist", "days": 7})
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_reviews"] == 0
        assert body["by_category"] == []
        assert len(body["by_day"]) == 7
        assert all(d["critical"] == 0 for d in body["by_day"])
