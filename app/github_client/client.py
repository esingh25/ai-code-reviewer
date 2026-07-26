"""Thin wrapper around PyGithub plus a raw-diff fetch.

PyGithub is great for object navigation (PR -> commits -> review comments) but
its ``get_files()`` only returns per-file patches, not the unified diff format
we want to feed Claude. So for the diff we hit GitHub's REST API directly with
the ``application/vnd.github.v3.diff`` media type. Everything else goes through
PyGithub.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

import httpx
from github import Auth, Github
from github.PullRequest import PullRequest

from app.config import get_settings
from app.github_client.diff_parser import parse_unified_diff
from app.models.schemas import ParsedDiff, ReviewResult

logger = logging.getLogger(__name__)

_GITHUB_API = "https://api.github.com"


@dataclass(slots=True)
class PRContext:
    """Everything the AI reviewer needs about one PR.

    Built once per review job by :meth:`GitHubClient.collect_pr_context` so
    Phase 2's context builder doesn't have to know anything about GitHub.
    """

    repo_full_name: str
    pr_number: int
    title: str
    body: str
    base_ref: str
    head_ref: str
    head_sha: str
    author_login: str
    diff: ParsedDiff
    recent_commit_messages: list[str]
    existing_review_comments: list[str]


class GitHubClient:
    """High-level helpers backed by PyGithub + httpx.

    A single instance is safe to reuse for the lifetime of the worker. PyGithub
    handles connection pooling; we keep one httpx.Client open for raw-diff
    fetches so we don't pay TCP setup per request.
    """

    def __init__(self, token: Optional[str] = None) -> None:
        token = token or get_settings().github_token
        self._gh = Github(auth=Auth.Token(token))
        self._http = httpx.Client(
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "ai-code-reviewer/0.1",
            },
            timeout=30.0,
        )

    # ------------------------------------------------------------------ #
    # Public surface
    # ------------------------------------------------------------------ #

    def collect_pr_context(self, repo_full_name: str, pr_number: int) -> PRContext:
        """Bundle every piece of data the reviewer needs about a PR."""

        pr = self._get_pr(repo_full_name, pr_number)
        diff_text = self._fetch_raw_diff(repo_full_name, pr_number)
        parsed = parse_unified_diff(diff_text)

        return PRContext(
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            title=pr.title or "",
            body=pr.body or "",
            base_ref=pr.base.ref,
            head_ref=pr.head.ref,
            head_sha=pr.head.sha,
            author_login=(pr.user.login if pr.user else ""),
            diff=parsed,
            recent_commit_messages=self._recent_commit_messages(pr, limit=10),
            existing_review_comments=self._existing_review_comments(pr),
        )

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    def _get_pr(self, repo_full_name: str, pr_number: int) -> PullRequest:
        return self._gh.get_repo(repo_full_name).get_pull(pr_number)

    def _fetch_raw_diff(self, repo_full_name: str, pr_number: int) -> str:
        """Return the unified diff for a PR.

        We request the ``application/vnd.github.v3.diff`` media type because
        PyGithub doesn't expose it. ``follow_redirects`` is on because GitHub
        302s diff requests to a signed CDN URL.
        """

        url = f"{_GITHUB_API}/repos/{repo_full_name}/pulls/{pr_number}"
        resp = self._http.get(
            url,
            headers={"Accept": "application/vnd.github.v3.diff"},
            follow_redirects=True,
        )
        resp.raise_for_status()
        return resp.text

    def _recent_commit_messages(self, pr: PullRequest, *, limit: int) -> list[str]:
        try:
            commits = list(pr.get_commits())[-limit:]
            return [c.commit.message for c in commits]
        except Exception as exc:  # noqa: BLE001 — degrade gracefully
            logger.warning("could not fetch commits for PR #%s: %s", pr.number, exc)
            return []

    def _existing_review_comments(self, pr: PullRequest) -> list[str]:
        """Fetch prior inline review comments so we don't repeat ourselves."""

        try:
            return [c.body for c in pr.get_review_comments() if c.body]
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "could not fetch existing review comments for PR #%s: %s", pr.number, exc
            )
            return []

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------ #
    # Posting the review
    # ------------------------------------------------------------------ #

    def post_review(
        self,
        repo_full_name: str,
        pr_number: int,
        head_sha: str,
        review: ReviewResult,
    ) -> dict:
        """Post the review as one GitHub PR review with inline comments.

        Uses ``POST /repos/{owner}/{repo}/pulls/{n}/reviews`` directly rather
        than PyGithub because we want the modern ``line`` + ``side`` comment
        schema (PyGithub's helper still uses the legacy ``position`` field,
        which is awkward to compute from a structured diff).

        The review ``event`` is chosen from the merged severity:
        * ``critical`` or ``major`` -> ``REQUEST_CHANGES``
        * everything else           -> ``COMMENT`` (advisory, doesn't block merge)

        Inline comments anchor to the head SHA. If the PR has moved on since
        the review started (force-push), GitHub will reject any comment whose
        line is no longer in the diff — those get filtered into a follow-up
        ``post_summary_comment`` call by the caller.
        """

        event = (
            "REQUEST_CHANGES"
            if review.severity in ("critical", "major")
            else "COMMENT"
        )

        comments_payload = [
            {
                "path": c.file,
                "line": c.line,
                "side": "RIGHT",  # comment on the new version of the file
                "body": _format_comment_body(c),
            }
            for c in review.comments
        ]

        body = {
            "commit_id": head_sha,
            "event": event,
            "body": _format_review_body(review),
            "comments": comments_payload,
        }

        url = f"{_GITHUB_API}/repos/{repo_full_name}/pulls/{pr_number}/reviews"
        resp = self._http.post(url, json=body)
        resp.raise_for_status()
        return resp.json()

    def post_summary_comment(self, repo_full_name: str, pr_number: int, body: str) -> dict:
        """Post a top-level (non-inline) comment on the PR.

        Useful for the "PR too large to review inline" path, or to follow up
        a review when several inline comments were rejected (e.g. because
        the lines no longer exist after a force-push).
        """

        url = f"{_GITHUB_API}/repos/{repo_full_name}/issues/{pr_number}/comments"
        resp = self._http.post(url, json={"body": body})
        resp.raise_for_status()
        return resp.json()


# --------------------------------------------------------------------------- #
# Markdown rendering for the GitHub comments
# --------------------------------------------------------------------------- #


_SEVERITY_BADGE: dict[str, str] = {
    "critical": "🔴 **CRITICAL**",
    "major": "🟠 **MAJOR**",
    "minor": "🟡 **MINOR**",
    "pass": "🟢 **PASS**",
}


def _format_review_body(review: ReviewResult) -> str:
    """Top-level review body shown above the inline comments."""

    badge = _SEVERITY_BADGE.get(review.severity, review.severity.upper())
    model = review.model_version or "claude (model unknown)"
    return (
        f"## AI Code Review — {badge}\n\n"
        f"{review.summary}\n\n"
        f"<sub>Reviewed by `{model}`. This is an automated review; treat it as a "
        f"second opinion, not a gate.</sub>"
    )


def _format_comment_body(c) -> str:
    """One inline comment, with severity badge and optional suggestion block."""

    badge = _SEVERITY_BADGE.get(c.severity, c.severity.upper())
    parts = [f"{badge} ({c.category}) — {c.message}"]
    if c.suggestion:
        # GitHub renders ```suggestion blocks as a "Commit suggestion" button
        # in the PR UI, which is exactly what we want when Claude proposes a
        # concrete replacement.
        parts.append(f"```suggestion\n{c.suggestion}\n```")
    return "\n\n".join(parts)
