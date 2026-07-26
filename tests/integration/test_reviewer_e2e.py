"""End-to-end integration test against the real Claude API.

This test is **opt-in** — it makes real Anthropic API calls and is excluded
from the default pytest run. To execute it::

    AICR_RUN_INTEGRATION=1 ANTHROPIC_API_KEY=sk-ant-... pytest -m integration

It verifies the full review pipeline against a contrived diff that contains
an obvious SQL injection: we expect the security pass to surface a critical
finding pointing at the right file and line. We assert on *behavior*, not
exact wording — Claude's phrasing isn't deterministic and tests that pin it
become flaky test failures rather than signal.
"""

from __future__ import annotations

import os

import pytest

from app.github_client.client import PRContext
from app.github_client.diff_parser import parse_unified_diff


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("AICR_RUN_INTEGRATION") != "1"
        or not os.getenv("ANTHROPIC_API_KEY", "").startswith("sk-ant-"),
        reason="set AICR_RUN_INTEGRATION=1 and a real ANTHROPIC_API_KEY to run",
    ),
]


SQL_INJECTION_DIFF = """\
diff --git a/app/users.py b/app/users.py
index 1111111..2222222 100644
--- a/app/users.py
+++ b/app/users.py
@@ -3,5 +3,7 @@ def lookup_user(conn, username):
     # Look up a user by username.
-    cursor = conn.cursor()
-    cursor.execute("SELECT * FROM users WHERE id = 1")
-    return cursor.fetchone()
+    cursor = conn.cursor()
+    query = "SELECT * FROM users WHERE name = '" + username + "'"
+    cursor.execute(query)
+    return cursor.fetchone()
"""


@pytest.mark.asyncio
async def test_reviewer_flags_obvious_sql_injection() -> None:
    from app.ai.reviewer import review_pr

    ctx = PRContext(
        repo_full_name="aicr-tests/sandbox",
        pr_number=1,
        title="Add username lookup",
        body="Adds a helper to look up users by username.",
        base_ref="main",
        head_ref="feature/lookup",
        head_sha="0123456789abcdef0123456789abcdef01234567",
        author_login="ekams25",
        diff=parse_unified_diff(SQL_INJECTION_DIFF),
        recent_commit_messages=["Add username lookup"],
        existing_review_comments=[],
    )

    result = await review_pr(ctx)

    # The security pass MUST surface at least one finding for this diff.
    sec_comments = [c for c in result.comments if c.category == "security"]
    assert sec_comments, "expected at least one security finding for SQL injection"

    # Verdict should not be 'pass' — the diff is a textbook injection.
    assert result.severity in ("critical", "major")

    # At least one finding should point at app/users.py near the injected
    # query construction (lines 4-6 in the new file).
    on_target = [c for c in sec_comments if c.file == "app/users.py" and 3 <= c.line <= 7]
    assert on_target, (
        f"security comments found, but none anchored to app/users.py lines 3-7. "
        f"Comments: {[(c.file, c.line) for c in sec_comments]}"
    )
