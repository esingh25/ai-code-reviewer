"""Tests for the unified-diff parser."""

from __future__ import annotations

from app.github_client.diff_parser import parse_unified_diff


class TestParseUnifiedDiff:
    def test_empty_diff(self) -> None:
        assert parse_unified_diff("").file_count == 0
        assert parse_unified_diff("   \n").file_count == 0

    def test_parses_fixture_diff(self, sample_diff_text: str) -> None:
        parsed = parse_unified_diff(sample_diff_text)

        assert parsed.file_count == 2
        paths = {f.path for f in parsed.files}
        assert paths == {"app/auth.py", "app/utils/new_helper.py"}

    def test_classifies_added_file(self, sample_diff_text: str) -> None:
        parsed = parse_unified_diff(sample_diff_text)
        helper = next(f for f in parsed.files if f.path == "app/utils/new_helper.py")
        assert helper.status == "added"
        # New file with 4 lines — all additions.
        assert len(helper.hunks) == 1
        assert all(line.kind == "addition" for line in helper.hunks[0].lines if line.content)

    def test_modified_file_tracks_line_numbers(self, sample_diff_text: str) -> None:
        parsed = parse_unified_diff(sample_diff_text)
        auth = next(f for f in parsed.files if f.path == "app/auth.py")
        assert auth.status == "modified"
        assert len(auth.hunks) == 1
        hunk = auth.hunks[0]
        # additions should have new_line_no but no old_line_no
        additions = [ln for ln in hunk.lines if ln.kind == "addition"]
        assert additions, "expected at least one added line"
        assert all(ln.new_line_no is not None and ln.old_line_no is None for ln in additions)

        # deletions: old line number present, new line number absent
        deletions = [ln for ln in hunk.lines if ln.kind == "deletion"]
        assert deletions, "expected the password-compare deletion"
        assert all(ln.old_line_no is not None and ln.new_line_no is None for ln in deletions)
