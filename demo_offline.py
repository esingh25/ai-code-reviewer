"""Offline demo — run the review pipeline end-to-end with no API keys.

Usage (from the repo root, after ``pip install -r requirements.txt``):

    python demo_offline.py

What it exercises (all production code paths):

* ``parse_unified_diff``  (app/github_client/diff_parser.py) on the bundled
  fixture ``tests/fixtures/sample_diff.diff``.
* ``review_pr_with_caller``  (app/ai/reviewer.py) — the reviewer's injected
  pass-runner seam. The three Claude passes are stubbed with canned findings;
  the merge, dedupe, and severity-ranking logic is the real thing.
* ``_format_review_body`` / ``_format_comment_body``
  (app/github_client/client.py) — the exact markdown the worker posts to
  GitHub.

Nothing here touches the network, a database, or a broker. For a live run
against the real Claude API, see DEMO.md section 6.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

# Settings requires these to exist; the demo never uses their values.
os.environ.setdefault("GITHUB_WEBHOOK_SECRET", "demo-secret")
os.environ.setdefault("GITHUB_TOKEN", "demo-token")
os.environ.setdefault("ANTHROPIC_API_KEY", "demo-key")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

from app.ai.reviewer import review_pr_with_caller  # noqa: E402
from app.github_client.client import (  # noqa: E402
    PRContext,
    _format_comment_body,
    _format_review_body,
)
from app.github_client.diff_parser import parse_unified_diff  # noqa: E402
from app.models.schemas import ReviewComment, ReviewResult  # noqa: E402

FIXTURE = Path(__file__).parent / "tests" / "fixtures" / "sample_diff.diff"

# Canned per-pass findings. In production these come from Claude; the point
# of the demo is everything that happens around the model call.
_STUB_RESULTS: dict[str, ReviewResult] = {
    "security": ReviewResult(
        summary="Login now hashes with bcrypt; log line leaks the username at INFO level.",
        severity="major",
        comments=[
            ReviewComment(
                file="app/auth.py",
                line=12,
                category="security",
                severity="major",
                message=(
                    "Logging the username on every successful login writes PII "
                    "into app logs; log a stable user id instead."
                ),
                suggestion='        log.info("login ok for user_id=%s", user.id)',
            )
        ],
    ),
    "architecture": ReviewResult(
        summary="Change is well-scoped to the auth module.",
        severity="pass",
        comments=[],
    ),
    "quality": ReviewResult(
        summary="New helper lacks type hints.",
        severity="minor",
        comments=[
            ReviewComment(
                file="app/utils/new_helper.py",
                line=1,
                category="quality",
                severity="minor",
                message="Add type hints so mypy can check callers.",
                suggestion="def add(a: int, b: int) -> int:",
            )
        ],
    ),
}


async def _stub_pass_runner(pass_def, payload) -> ReviewResult:
    """Stand-in for one Claude pass — same signature the reviewer injects."""

    return _STUB_RESULTS[pass_def.name]


def main() -> int:
    diff_text = FIXTURE.read_text(encoding="utf-8")
    parsed = parse_unified_diff(diff_text)

    print("=== 1. Structured diff (real parser output) ===")
    for f in parsed.files:
        print(f"file: {f.path}  status: {f.status}  hunks: {len(f.hunks)}")
        for h in f.hunks:
            print(
                f"  hunk @@ -{h.old_start},{h.old_length} "
                f"+{h.new_start},{h.new_length} @@"
            )
            for ln in h.lines:
                print(
                    f"    {ln.kind:<9} old={str(ln.old_line_no):<5} "
                    f"new={str(ln.new_line_no):<5} {ln.content!r}"
                )

    ctx = PRContext(
        repo_full_name="octocat/hello-world",
        pr_number=42,
        title="Switch login to bcrypt",
        body="Replaces plaintext password comparison with bcrypt.",
        base_ref="main",
        head_ref="feature/bcrypt",
        head_sha="2222222",
        author_login="octocat",
        diff=parsed,
        recent_commit_messages=["Switch to bcrypt verify"],
        existing_review_comments=[],
    )

    merged = asyncio.run(review_pr_with_caller(ctx, _stub_pass_runner))
    merged.model_version = "claude-sonnet-4-6"

    print()
    print("=== 2. Merged verdict (real merge logic) ===")
    print(f"severity: {merged.severity}   comments: {len(merged.comments)}")

    print()
    print("=== 3. GitHub review body the worker would post ===")
    print(_format_review_body(merged))

    print()
    print("=== 4. Inline comments the worker would post ===")
    for c in merged.comments:
        print(f"--- {c.file}:{c.line} ---")
        print(_format_comment_body(c))
        print()
    return 0


if __name__ == "__main__":
    # Windows consoles may default to a legacy codepage; the severity badges
    # are emoji.
    if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
