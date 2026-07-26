"""Parse a unified diff into structured :class:`ParsedDiff` objects.

We use the ``unidiff`` library to do the lexing, then translate its objects
into our own Pydantic schemas so the rest of the app never has to import a
third-party type. This decoupling makes the diff parser cheap to swap out
(e.g. for a streaming parser if we hit huge PRs).
"""

from __future__ import annotations

from typing import Iterable

from unidiff import PatchSet
from unidiff.patch import Line as UDLine, PatchedFile

from app.models.schemas import DiffFile, DiffHunk, DiffLine, ParsedDiff


def parse_unified_diff(diff_text: str) -> ParsedDiff:
    """Parse a unified diff string into a :class:`ParsedDiff`.

    Empty or whitespace-only input yields a ParsedDiff with no files rather
    than raising — webhook handlers can safely call this on an empty diff
    (e.g. a PR with only metadata changes).
    """

    if not diff_text or not diff_text.strip():
        return ParsedDiff(files=[])

    patch = PatchSet(diff_text)
    return ParsedDiff(files=[_to_diff_file(pf) for pf in patch])


def _to_diff_file(pf: PatchedFile) -> DiffFile:
    if pf.is_added_file:
        status = "added"
    elif pf.is_removed_file:
        status = "removed"
    elif pf.is_rename:
        status = "renamed"
    else:
        status = "modified"

    return DiffFile(
        path=pf.target_file.removeprefix("b/") if pf.target_file else pf.path,
        old_path=pf.source_file.removeprefix("a/") if pf.is_rename else None,
        status=status,
        is_binary=pf.is_binary_file,
        hunks=[_to_hunk(h) for h in pf],
    )


def _to_hunk(h) -> DiffHunk:  # h is unidiff.patch.Hunk
    return DiffHunk(
        old_start=h.source_start,
        old_length=h.source_length,
        new_start=h.target_start,
        new_length=h.target_length,
        header=h.section_header or "",
        lines=list(_to_lines(h)),
    )


def _to_lines(hunk) -> Iterable[DiffLine]:
    for ln in hunk:  # ln: UDLine
        yield DiffLine(
            kind=_line_kind(ln),
            content=ln.value.rstrip("\n"),
            old_line_no=ln.source_line_no,
            new_line_no=ln.target_line_no,
        )


def _line_kind(ln: UDLine) -> str:
    if ln.is_added:
        return "addition"
    if ln.is_removed:
        return "deletion"
    return "context"
