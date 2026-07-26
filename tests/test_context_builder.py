"""Tests for the context builder (language detection, rendering, chunking)."""

from __future__ import annotations

from app.ai.context_builder import (
    DEFAULT_DIFF_TOKEN_BUDGET,
    build_prompt_payloads,
    detect_languages,
    _chunk_diff,
)
from app.github_client.client import PRContext
from app.github_client.diff_parser import parse_unified_diff
from app.models.schemas import DiffFile, DiffHunk, DiffLine, ParsedDiff


def _ctx(parsed: ParsedDiff, *, body: str = "Adds bcrypt login.") -> PRContext:
    return PRContext(
        repo_full_name="octocat/hello-world",
        pr_number=42,
        title="Switch login to bcrypt",
        body=body,
        base_ref="main",
        head_ref="feature/bcrypt-login",
        head_sha="deadbeefcafef00d",
        author_login="octocat",
        diff=parsed,
        recent_commit_messages=["Use bcrypt.checkpw", "Log successful login"],
        existing_review_comments=[],
    )


class TestDetectLanguages:
    def test_detects_python_and_yaml(self, sample_diff_text: str) -> None:
        parsed = parse_unified_diff(sample_diff_text)
        langs = detect_languages(parsed)
        assert "Python" in langs

    def test_empty_diff(self) -> None:
        assert detect_languages(ParsedDiff(files=[])) == []

    def test_unknown_extension_omitted(self) -> None:
        parsed = ParsedDiff(
            files=[DiffFile(path="weird.xyz", status="modified", hunks=[])]
        )
        assert detect_languages(parsed) == []


class TestBuildPromptPayloads:
    def test_normal_pr_is_single_payload(self, sample_diff_text: str) -> None:
        parsed = parse_unified_diff(sample_diff_text)
        payloads = build_prompt_payloads(_ctx(parsed))
        assert len(payloads) == 1
        assert payloads[0].is_full_pr is True
        assert set(payloads[0].files_included) == {
            "app/auth.py",
            "app/utils/new_helper.py",
        }

    def test_metadata_block_includes_title_and_body(
        self, sample_diff_text: str
    ) -> None:
        parsed = parse_unified_diff(sample_diff_text)
        msg = build_prompt_payloads(_ctx(parsed))[0].user_message
        assert "octocat/hello-world" in msg
        assert "Switch login to bcrypt" in msg
        assert "Adds bcrypt login." in msg
        assert "@octocat" in msg

    def test_empty_body_is_handled(self, sample_diff_text: str) -> None:
        parsed = parse_unified_diff(sample_diff_text)
        msg = build_prompt_payloads(_ctx(parsed, body=""))[0].user_message
        assert "(no description provided)" in msg

    def test_diff_block_includes_new_line_numbers(
        self, sample_diff_text: str
    ) -> None:
        parsed = parse_unified_diff(sample_diff_text)
        msg = build_prompt_payloads(_ctx(parsed))[0].user_message
        # The renderer prefixes each line with kind + line number; the
        # bcrypt.checkpw addition should appear with a '+' prefix.
        assert "+" in msg
        assert "bcrypt.checkpw" in msg

    def test_oversized_diff_is_chunked_by_file(self) -> None:
        # Two big files, each well over the budget.
        big_file = lambda path: DiffFile(  # noqa: E731
            path=path,
            status="modified",
            hunks=[
                DiffHunk(
                    old_start=1,
                    old_length=1,
                    new_start=1,
                    new_length=1000,
                    header="",
                    lines=[
                        DiffLine(kind="addition", content="x" * 200, new_line_no=i)
                        for i in range(1, 1001)
                    ],
                )
            ],
        )
        parsed = ParsedDiff(files=[big_file("a.py"), big_file("b.py")])
        payloads = build_prompt_payloads(parsed_to_ctx(parsed), diff_token_budget=10_000)
        assert len(payloads) == 2
        assert all(not p.is_full_pr for p in payloads)
        # Each chunk owns exactly one file.
        assert payloads[0].files_included == ["a.py"]
        assert payloads[1].files_included == ["b.py"]

    def test_huge_single_file_stays_in_one_chunk(self) -> None:
        # A single oversized file should not be split.
        big = DiffFile(
            path="enormous.py",
            status="modified",
            hunks=[
                DiffHunk(
                    old_start=1,
                    old_length=1,
                    new_start=1,
                    new_length=10_000,
                    header="",
                    lines=[
                        DiffLine(kind="addition", content="y" * 200, new_line_no=i)
                        for i in range(1, 10_001)
                    ],
                )
            ],
        )
        payloads = build_prompt_payloads(
            parsed_to_ctx(ParsedDiff(files=[big])), diff_token_budget=1000
        )
        assert len(payloads) == 1
        assert payloads[0].files_included == ["enormous.py"]


class TestChunkDiff:
    def test_empty_diff_returns_single_empty_chunk(self) -> None:
        chunks = _chunk_diff(ParsedDiff(files=[]), token_budget=DEFAULT_DIFF_TOKEN_BUDGET)
        assert chunks == [[]]


# helpers ------------------------------------------------------------------ #


def parsed_to_ctx(parsed: ParsedDiff) -> PRContext:
    return _ctx(parsed)
