"""Tests for the GitHub markdown rendering used in posted reviews.

We don't network here — just verify the body Claude+merge produces gets
rendered into the shape GitHub's API expects.
"""

from __future__ import annotations

from app.github_client.client import _format_comment_body, _format_review_body
from app.models.schemas import ReviewComment, ReviewResult


class TestFormatReviewBody:
    def test_includes_severity_badge_and_summary(self) -> None:
        review = ReviewResult(
            summary="One critical injection.",
            severity="critical",
            comments=[],
            model_version="claude-sonnet-4-6",
        )
        body = _format_review_body(review)
        assert "CRITICAL" in body
        assert "One critical injection." in body
        assert "claude-sonnet-4-6" in body

    def test_pass_review_shows_green_badge(self) -> None:
        review = ReviewResult(summary="All good.", severity="pass", comments=[])
        assert "PASS" in _format_review_body(review)


class TestFormatCommentBody:
    def test_no_suggestion(self) -> None:
        c = ReviewComment(
            file="x.py",
            line=10,
            category="security",
            severity="major",
            message="missing validation",
        )
        body = _format_comment_body(c)
        assert "MAJOR" in body
        assert "(security)" in body
        assert "missing validation" in body
        assert "```suggestion" not in body

    def test_with_suggestion_emits_github_suggestion_block(self) -> None:
        c = ReviewComment(
            file="x.py",
            line=10,
            category="quality",
            severity="minor",
            message="magic number",
            suggestion="TIMEOUT = 30",
        )
        body = _format_comment_body(c)
        assert "```suggestion" in body
        assert "TIMEOUT = 30" in body
