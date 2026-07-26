"""GitLab Merge Request client.

Implements the same surface as :class:`app.github_client.client.GitHubClient`
so the Celery worker can pick one at runtime based on the queued payload's
``source`` field. Specifically, this class exposes:

* ``collect_pr_context(project_path, mr_iid)`` — returns a :class:`PRContext`
  populated from GitLab's REST API.
* ``post_review(...)`` — posts inline review comments via the discussions API.
* ``post_summary_comment(...)`` — posts a top-level note.

GitLab's diff endpoint returns a structured JSON list rather than a unified
diff text, so we reconstruct unified-diff bytes per-file and feed them
through the same :func:`parse_unified_diff` we use for GitHub. That keeps
the downstream review pipeline source-agnostic.
"""

from __future__ import annotations

from typing import Optional
from urllib.parse import quote

import httpx

from app.config import get_settings
from app.github_client.client import PRContext
from app.github_client.diff_parser import parse_unified_diff
from app.models.schemas import ReviewResult


class GitLabClient:
    """Thin wrapper around the GitLab v4 REST API."""

    def __init__(self, token: Optional[str] = None, base_url: Optional[str] = None) -> None:
        settings = get_settings()
        token = token or settings.gitlab_token
        base = (base_url or settings.gitlab_base_url).rstrip("/")
        self._api = f"{base}/api/v4"
        self._http = httpx.Client(
            headers={
                "PRIVATE-TOKEN": token,
                "Accept": "application/json",
                "User-Agent": "ai-code-reviewer/0.1",
            },
            timeout=30.0,
        )

    # ------------------------------------------------------------------ #
    # Public surface
    # ------------------------------------------------------------------ #

    def collect_pr_context(self, project_path: str, mr_iid: int) -> PRContext:
        """Bundle the MR data the reviewer needs.

        ``project_path`` is the namespaced path (``group/project``); we
        URL-encode it for the API. ``mr_iid`` is the project-local
        merge request number that appears in the web UI.
        """

        project_enc = quote(project_path, safe="")

        mr = self._get(f"/projects/{project_enc}/merge_requests/{mr_iid}")
        changes = self._get(
            f"/projects/{project_enc}/merge_requests/{mr_iid}/changes"
        ).get("changes", [])
        diff_text = _gitlab_changes_to_unified_diff(changes)

        commits = self._get(
            f"/projects/{project_enc}/merge_requests/{mr_iid}/commits"
        )

        return PRContext(
            repo_full_name=project_path,
            pr_number=mr_iid,
            title=mr.get("title", ""),
            body=mr.get("description") or "",
            base_ref=mr.get("target_branch", ""),
            head_ref=mr.get("source_branch", ""),
            head_sha=mr.get("sha", ""),
            author_login=(mr.get("author") or {}).get("username", ""),
            diff=parse_unified_diff(diff_text),
            recent_commit_messages=[c.get("message", "") for c in commits[-10:]],
            existing_review_comments=[],
        )

    def post_review(
        self,
        project_path: str,
        mr_iid: int,
        head_sha: str,
        review: ReviewResult,
    ) -> dict:
        """Post the review as one top-level note + per-comment discussions.

        GitLab doesn't have a single "create review with N inline comments"
        call the way GitHub does; we post a top-level note for the summary
        and one discussion per inline comment. Position requires the MR's
        ``diff_refs`` (base/start/head SHA triple), which we fetch on demand.
        """

        from app.github_client.client import _format_comment_body, _format_review_body

        project_enc = quote(project_path, safe="")
        mr = self._get(f"/projects/{project_enc}/merge_requests/{mr_iid}")
        refs = mr.get("diff_refs") or {}

        # 1. Summary note (top-level).
        summary = self._post(
            f"/projects/{project_enc}/merge_requests/{mr_iid}/notes",
            json={"body": _format_review_body(review)},
        )

        # 2. Per-comment discussions. Best-effort: a comment whose line
        # isn't in the current diff returns 400; we count those rather
        # than aborting the whole post.
        posted = 0
        rejected = 0
        for c in review.comments:
            position = {
                "position_type": "text",
                "base_sha": refs.get("base_sha") or head_sha,
                "start_sha": refs.get("start_sha") or head_sha,
                "head_sha": refs.get("head_sha") or head_sha,
                "new_path": c.file,
                "new_line": c.line,
            }
            resp = self._http.post(
                f"{self._api}/projects/{project_enc}/merge_requests/{mr_iid}/discussions",
                json={"body": _format_comment_body(c), "position": position},
            )
            if resp.is_success:
                posted += 1
            else:
                rejected += 1
        return {"summary_note_id": summary.get("id"), "posted": posted, "rejected": rejected}

    def post_summary_comment(self, project_path: str, mr_iid: int, body: str) -> dict:
        project_enc = quote(project_path, safe="")
        return self._post(
            f"/projects/{project_enc}/merge_requests/{mr_iid}/notes",
            json={"body": body},
        )

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    def _get(self, path: str) -> dict | list:
        resp = self._http.get(f"{self._api}{path}")
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, *, json: dict) -> dict:
        resp = self._http.post(f"{self._api}{path}", json=json)
        resp.raise_for_status()
        return resp.json()


# --------------------------------------------------------------------------- #
# Diff translation
# --------------------------------------------------------------------------- #


def _gitlab_changes_to_unified_diff(changes: list[dict]) -> str:
    """Convert GitLab's ``/changes`` JSON to a unified-diff string.

    Each entry in ``changes`` looks like::

        {"old_path": "...", "new_path": "...", "new_file": bool,
         "renamed_file": bool, "deleted_file": bool, "diff": "@@ ... @@\\n..."}

    We prepend the file-header lines unidiff expects so the existing parser
    can ingest the result without any GitLab-specific logic.
    """

    parts: list[str] = []
    for c in changes:
        old = c.get("old_path") or "/dev/null"
        new = c.get("new_path") or "/dev/null"
        new_file = bool(c.get("new_file"))
        deleted = bool(c.get("deleted_file"))

        parts.append(f"diff --git a/{old} b/{new}")
        if new_file:
            parts.append("new file mode 100644")
            parts.append("--- /dev/null")
            parts.append(f"+++ b/{new}")
        elif deleted:
            parts.append("deleted file mode 100644")
            parts.append(f"--- a/{old}")
            parts.append("+++ /dev/null")
        else:
            parts.append(f"--- a/{old}")
            parts.append(f"+++ b/{new}")

        diff_body = (c.get("diff") or "").rstrip("\n")
        if diff_body:
            parts.append(diff_body)

    return "\n".join(parts) + ("\n" if parts else "")
