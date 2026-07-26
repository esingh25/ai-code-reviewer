"""Tests for the multi-pass reviewer.

We don't hit the real Anthropic API here. Instead we use
:func:`review_pr_with_caller` to inject a stub "run one pass" callable, which
lets us exercise the parallel/merge logic without network or API costs.

The integration test against the real Claude API is a separate, opt-in
fixture run in CI nightly — not part of the unit suite.
"""

from __future__ import annotations

import json

import pytest

from app.ai.reviewer import (
    _empty_result,
    _merge,
    _parse_pass_response,
    review_pr_with_caller,
)
from app.github_client.client import PRContext
from app.github_client.diff_parser import parse_unified_diff
from app.models.schemas import ReviewComment, ReviewResult


# --------------------------------------------------------------------------- #
# _parse_pass_response — Claude JSON → ReviewResult
# --------------------------------------------------------------------------- #


class TestParsePassResponse:
    def test_parses_well_formed_json(self) -> None:
        payload = json.dumps(
            {
                "summary": "One injection vulnerability found.",
                "severity": "critical",
                "comments": [
                    {
                        "file": "app/db.py",
                        "line": 17,
                        "category": "security",
                        "severity": "critical",
                        "message": "SQL string concatenation; use parameterized query.",
                        "suggestion": "cur.execute('... WHERE id = %s', (user_id,))",
                    }
                ],
            }
        )
        result = _parse_pass_response(payload, "security")
        assert result.severity == "critical"
        assert len(result.comments) == 1
        assert result.comments[0].file == "app/db.py"

    def test_invalid_json_degrades_gracefully(self) -> None:
        result = _parse_pass_response("not json at all", "quality")
        assert result.severity == "pass"
        assert result.comments == []
        assert "not valid JSON" in result.summary

    def test_missing_fields_caught_by_pydantic(self) -> None:
        # ``comments`` element missing required ``line`` — Pydantic should reject.
        payload = json.dumps(
            {
                "summary": "x",
                "severity": "minor",
                "comments": [
                    {
                        "file": "a.py",
                        "category": "quality",
                        "severity": "minor",
                        "message": "naming",
                    }
                ],
            }
        )
        result = _parse_pass_response(payload, "quality")
        assert result.comments == []


# --------------------------------------------------------------------------- #
# _merge — combine multiple pass results into one verdict
# --------------------------------------------------------------------------- #


class TestMerge:
    def test_severity_is_worst_observed(self) -> None:
        sec = ReviewResult(
            summary="One critical sec issue.",
            severity="critical",
            comments=[
                ReviewComment(
                    file="a.py",
                    line=1,
                    category="security",
                    severity="critical",
                    message="hardcoded secret",
                )
            ],
        )
        arch = ReviewResult(
            summary="Architecture ok.",
            severity="minor",
            comments=[
                ReviewComment(
                    file="b.py",
                    line=2,
                    category="architecture",
                    severity="minor",
                    message="long function",
                )
            ],
        )
        merged = _merge([sec, arch])
        assert merged.severity == "critical"
        assert len(merged.comments) == 2

    def test_dedupe_identical_comments_across_chunks(self) -> None:
        comment = ReviewComment(
            file="a.py",
            line=1,
            category="security",
            severity="major",
            message="missing input validation",
        )
        a = ReviewResult(summary="", severity="major", comments=[comment])
        b = ReviewResult(summary="", severity="major", comments=[comment])
        merged = _merge([a, b])
        assert len(merged.comments) == 1

    def test_all_clean_yields_pass(self) -> None:
        a = ReviewResult(summary="Looks ok.", severity="pass", comments=[])
        b = ReviewResult(summary="Looks ok.", severity="pass", comments=[])
        merged = _merge([a, b])
        assert merged.severity == "pass"
        assert "Looks good" in merged.summary

    def test_summary_includes_per_pass_bullets(self) -> None:
        a = ReviewResult(summary="No security issues.", severity="pass", comments=[])
        b = ReviewResult(summary="Two long functions.", severity="minor", comments=[])
        merged = _merge([a, b])
        assert "No security issues." in merged.summary
        assert "Two long functions." in merged.summary


# --------------------------------------------------------------------------- #
# review_pr_with_caller — full pipeline against a stubbed pass runner
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_review_pipeline_runs_all_three_passes(sample_diff_text: str) -> None:
    ctx = _make_ctx(sample_diff_text)
    pass_calls: list[str] = []

    async def stub_runner(pass_def, _payload) -> ReviewResult:
        pass_calls.append(pass_def.name)
        return ReviewResult(
            summary=f"{pass_def.name} pass complete.",
            severity="minor" if pass_def.name == "architecture" else "pass",
            comments=[],
        )

    result = await review_pr_with_caller(ctx, stub_runner)
    assert sorted(pass_calls) == ["architecture", "quality", "security"]
    assert result.severity == "pass"  # no comments → top-level is pass


@pytest.mark.asyncio
async def test_review_pipeline_survives_one_pass_failing(sample_diff_text: str) -> None:
    ctx = _make_ctx(sample_diff_text)

    async def stub_runner(pass_def, _payload) -> ReviewResult:
        if pass_def.name == "security":
            raise RuntimeError("simulated API failure")
        return ReviewResult(
            summary=f"{pass_def.name} pass complete.",
            severity="pass",
            comments=[],
        )

    result = await review_pr_with_caller(ctx, stub_runner)
    # The other two passes completed; we still get a result back.
    assert "architecture" in result.summary or "quality" in result.summary


@pytest.mark.asyncio
async def test_review_pipeline_when_all_passes_fail(sample_diff_text: str) -> None:
    ctx = _make_ctx(sample_diff_text)

    async def stub_runner(_pass, _payload) -> ReviewResult:
        raise RuntimeError("everything is on fire")

    result = await review_pr_with_caller(ctx, stub_runner)
    assert result.severity == "pass"
    assert "failed" in result.summary.lower()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _make_ctx(diff_text: str) -> PRContext:
    return PRContext(
        repo_full_name="octocat/hello-world",
        pr_number=42,
        title="Switch login to bcrypt",
        body="Adds bcrypt login.",
        base_ref="main",
        head_ref="feature/bcrypt-login",
        head_sha="deadbeefcafef00d",
        author_login="octocat",
        diff=parse_unified_diff(diff_text),
        recent_commit_messages=[],
        existing_review_comments=[],
    )


def test_empty_result_helper() -> None:
    r = _empty_result("foo")
    assert r.summary == "foo"
    assert r.severity == "pass"
    assert r.comments == []
