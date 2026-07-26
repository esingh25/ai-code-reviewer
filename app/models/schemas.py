"""Pydantic schemas shared across the app.

Three families of models:

1. **Webhook input** — the subset of the GitHub ``pull_request`` event we need.
2. **Structured diff** — what the diff parser produces; the AI layer consumes this.
3. **Review output** — the JSON schema Claude must return, mirrored to API responses.

Keeping these in one place gives every layer (webhook, github_client, ai,
celery_tasks) a single source of truth.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

# --------------------------------------------------------------------------- #
# Webhook input
# --------------------------------------------------------------------------- #

class Repository(BaseModel):
    model_config = ConfigDict(extra="ignore")

    full_name: str  # "owner/repo"
    name: str
    private: bool = False


class PullRequestRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    number: int
    title: str
    body: Optional[str] = None
    head_sha: str = ""
    base_ref: str = ""
    head_ref: str = ""
    user_login: str = ""


class PullRequestEvent(BaseModel):
    """The slice of the GitHub PR webhook payload we care about.

    GitHub sends a large nested JSON object; we extract just what the review
    pipeline needs. Using ``extra="ignore"`` keeps us resilient to GitHub
    adding new fields. ``action`` is a plain ``str`` (not a Literal) because
    GitHub adds new action types over time and we'd rather ignore unknown
    ones than 400 the webhook.
    """

    model_config = ConfigDict(extra="ignore")

    action: str
    repository: Repository
    pull_request: PullRequestRef
    delivery_id: Optional[str] = None  # filled in from the X-GitHub-Delivery header


# --------------------------------------------------------------------------- #
# Structured diff
# --------------------------------------------------------------------------- #


class DiffLine(BaseModel):
    """A single line within a hunk.

    ``new_line_no`` / ``old_line_no`` are None when the line doesn't exist on
    that side of the diff (i.e. pure additions have no old line number).
    """

    kind: Literal["context", "addition", "deletion"]
    content: str
    old_line_no: Optional[int] = None
    new_line_no: Optional[int] = None


class DiffHunk(BaseModel):
    """A contiguous changed region within a file."""

    old_start: int
    old_length: int
    new_start: int
    new_length: int
    header: str
    lines: list[DiffLine]


class DiffFile(BaseModel):
    """One file's worth of changes, broken into hunks."""

    path: str  # the "new" path (post-change)
    old_path: Optional[str] = None  # set when the file was renamed
    status: Literal["added", "modified", "removed", "renamed"] = "modified"
    is_binary: bool = False
    hunks: list[DiffHunk] = Field(default_factory=list)


class ParsedDiff(BaseModel):
    """A whole PR diff after parsing."""

    files: list[DiffFile]

    @property
    def file_count(self) -> int:
        return len(self.files)


# --------------------------------------------------------------------------- #
# Claude review output
# --------------------------------------------------------------------------- #

Severity = Literal["critical", "major", "minor", "pass"]
CommentSeverity = Literal["critical", "major", "minor"]
Category = Literal["security", "architecture", "quality"]


class ReviewComment(BaseModel):
    """A single actionable review comment to post on the PR."""

    file: str
    line: int
    category: Category
    severity: CommentSeverity
    message: str
    suggestion: Optional[str] = None


class ReviewResult(BaseModel):
    """Top-level review output — mirrors what we ask Claude to return.

    The same model is used both as the strict JSON schema Claude is prompted
    to emit and as the response payload of ``GET /reviews/{pr_id}``.
    """

    # ``model_version`` collides with Pydantic's "model_" protected namespace
    # for v2 — we explicitly clear it because we mean LLM model, not Pydantic.
    model_config = ConfigDict(protected_namespaces=())

    summary: str
    severity: Severity
    comments: list[ReviewComment] = Field(default_factory=list)
    model_version: Optional[str] = None
    generated_at: Optional[datetime] = None


# --------------------------------------------------------------------------- #
# API response/request models (Phase 3)
# --------------------------------------------------------------------------- #


class StoredReviewComment(BaseModel):
    """A review comment as persisted, with the DB id needed for feedback."""

    id: int
    file: str
    line: int
    category: Category
    severity: CommentSeverity
    message: str
    suggestion: Optional[str] = None


class StoredReview(BaseModel):
    """Response shape for ``GET /reviews/{review_id}``."""

    model_config = ConfigDict(protected_namespaces=())

    id: int
    repo_full_name: str
    pr_number: int
    head_sha: str
    summary: str
    severity: Severity
    model_version: str
    processing_time_ms: Optional[int] = None
    created_at: datetime
    comments: list[StoredReviewComment] = Field(default_factory=list)


class FeedbackCreate(BaseModel):
    """Request body for ``POST /feedback``."""

    comment_id: int
    rating: int = Field(description="+1 for thumbs up, -1 for thumbs down")
    note: Optional[str] = None


class FeedbackStored(BaseModel):
    """Response body for ``POST /feedback``."""

    id: int
    comment_id: int
    rating: int
    created_at: datetime


# --------------------------------------------------------------------------- #
# Dashboard stats (stretch goal)
# --------------------------------------------------------------------------- #


class RepoStat(BaseModel):
    """One row in the repo-selector dropdown."""

    repo_full_name: str
    review_count: int
    last_reviewed_at: datetime


class DailySeverityCounts(BaseModel):
    """Severity histogram for one day, used by the trend chart."""

    date: str  # ISO date (YYYY-MM-DD)
    critical: int = 0
    major: int = 0
    minor: int = 0
    # "pass" is a reserved word; alias on the wire.
    passed: int = Field(default=0, alias="pass")

    model_config = ConfigDict(populate_by_name=True)


class CategoryCount(BaseModel):
    category: Category
    count: int


class RepoStats(BaseModel):
    """Bundled stats response — one HTTP round-trip per dashboard load."""

    repo_full_name: str
    window_days: int
    total_reviews: int
    by_day: list[DailySeverityCounts]
    by_category: list[CategoryCount]


# --------------------------------------------------------------------------- #
# Re-review + PR description (stretch goals)
# --------------------------------------------------------------------------- #


class ReReviewRequest(BaseModel):
    """Body for ``POST /reviews/rerun``."""

    repo_full_name: str
    pr_number: int


class ReReviewResponse(BaseModel):
    status: str
    task_id: str
    repo_full_name: str
    pr_number: int


class PRDescriptionRequest(BaseModel):
    """Body for ``POST /pr-description``."""

    repo_full_name: str
    pr_number: int


class PRDescription(BaseModel):
    """The suggested PR description Claude produced.

    Mirrored as the structured JSON schema we hand to Claude — see
    :mod:`app.ai.pr_description`.
    """

    title: str = Field(description="Suggested PR title (under 70 chars).")
    summary: str = Field(description="2-4 sentence overview of what the PR does and why.")
    changes: list[str] = Field(
        default_factory=list,
        description="Bullet list of concrete changes the diff makes.",
    )
    testing_notes: str = Field(
        default="",
        description="What the reviewer should test / how the author verified it.",
    )
