# Demo & sample output

Everything on this page was produced by running code in this repo. The
"offline" sections need **no API keys, no Docker, no database** — they drive
the real pipeline with the model pass stubbed through the same seam the unit
tests use (`review_pr_with_caller` in `app/ai/reviewer.py`). Only the final
section calls the live Claude API.

## 1. What a finished review looks like on GitHub

The worker posts one PR review whose body is rendered by
`_format_review_body` in `app/github_client/client.py`. Output below is that
function's real output for a merged 3-pass result (model pass stubbed;
merge, severity ranking, and markdown rendering are the production code
paths):

```markdown
## AI Code Review — 🟠 **MAJOR**

Significant issues to address before merging. 2 comment(s) across security, architecture, and quality passes.

- Login now hashes with bcrypt; log line leaks the username at INFO level.
- Change is well-scoped to the auth module.
- New helper lacks type hints.

<sub>Reviewed by `claude-sonnet-4-6`. This is an automated review; treat it as a second opinion, not a gate.</sub>
```

Each finding becomes an inline comment anchored to `line` + `side` on the
new file version, rendered by `_format_comment_body` (the `suggestion`
fence shows GitHub's "Commit suggestion" button):

````markdown
🟠 **MAJOR** (security) — Logging the username on every successful login writes PII into app logs; log a stable user id instead.

```suggestion
        log.info("login ok for user_id=%s", user.id)
```
````

## 2. Reproduce it offline (no keys)

From the repo root with dependencies installed (`pip install -r
requirements.txt`):

```bash
python demo_offline.py
```

`demo_offline.py` (repo root) parses `tests/fixtures/sample_diff.diff` with
the real diff parser, runs the real merge over three stubbed pass results,
and prints the exact GitHub markdown from section 1 plus the structured
diff. Sample of the parser output it prints:

```
file: app/auth.py  status: modified  hunks: 1
  hunk @@ -10,6 +10,8 @@
    context   old=10    new=10    '    user = db.find_user(username)'
    ...
    deletion  old=13    new=None  '    if user.password == password:'
    addition  old=None  new=14    '    if bcrypt.checkpw(password.encode(), user.password_hash):'
file: app/utils/new_helper.py  status: added  hunks: 1
```

## 3. Real API responses

Captured from the FastAPI app running against in-memory SQLite via
`fastapi.testclient` (same harness as `tests/test_api_reviews.py`), with one
review row saved through `app/db/repository.py`:

`GET /reviews/1` → `200`

```json
{
  "id": 1,
  "repo_full_name": "octocat/hello-world",
  "pr_number": 42,
  "head_sha": "2222222",
  "summary": "Significant issues to address before merging. 2 comment(s) across security, architecture, and quality passes.",
  "severity": "major",
  "model_version": "claude-sonnet-4-6",
  "processing_time_ms": 41876,
  "created_at": "2026-07-26T06:02:10.256193",
  "comments": [
    {
      "id": 1,
      "file": "app/auth.py",
      "line": 12,
      "category": "security",
      "severity": "major",
      "message": "Logging the username on every successful login writes PII into app logs; log a stable user id instead.",
      "suggestion": "        log.info(\"login ok for user_id=%s\", user.id)"
    },
    {
      "id": 2,
      "file": "app/utils/new_helper.py",
      "line": 1,
      "category": "quality",
      "severity": "minor",
      "message": "Add type hints so mypy can check callers.",
      "suggestion": "def add(a: int, b: int) -> int:"
    }
  ]
}
```

`GET /stats?repo=octocat/hello-world&days=7` → `200` (by_day trimmed to the
last two entries; the endpoint zero-fills missing days so charts render a
continuous axis):

```json
{
  "repo_full_name": "octocat/hello-world",
  "window_days": 7,
  "total_reviews": 1,
  "by_day": [
    { "date": "2026-07-25", "critical": 0, "major": 0, "minor": 0, "pass": 0 },
    { "date": "2026-07-26", "critical": 0, "major": 1, "minor": 0, "pass": 0 }
  ],
  "by_category": [
    { "category": "quality", "count": 1 },
    { "category": "security", "count": 1 }
  ]
}
```

## 4. Test suite

```
$ pytest -q
70 passed, 1 skipped in 2.28s
```

(Run July 2026, Python 3.11, Windows 11. The skip is the opt-in live-API
integration test — see below.)

## 5. Diff parser micro-benchmark

Measured July 2026 on a Windows 11 dev machine, Python 3.11 (single
process, `time.perf_counter` around `parse_unified_diff` on the 2-file
fixture diff; run-to-run variance on a desktop OS is real, so a range is
reported across several runs):

```
10000 parses of the 2-file fixture diff in 0.8–1.1s
(≈9,000–12,500 parses/sec, ≈0.08–0.11 ms per parse)
```

Reproduce:

```bash
python - <<'PY'
import time
from app.github_client.diff_parser import parse_unified_diff
text = open("tests/fixtures/sample_diff.diff", encoding="utf-8").read()
N = 10_000
t0 = time.perf_counter()
for _ in range(N):
    parse_unified_diff(text)
dt = time.perf_counter() - t0
print(f"{N} parses in {dt:.2f}s ({N/dt:,.0f}/sec)")
PY
```

Parsing is nowhere near the bottleneck — the Claude passes dominate
end-to-end latency, which is why `aicr_review_processing_seconds` (the
Prometheus histogram in `app/observability/metrics.py`) wraps the
fetch+review span.

## 6. Live end-to-end run (real Claude API)

Two options, both need real secrets in `.env` (see `.env.example`):

* **Full stack:** `docker compose up --build`, expose the API with ngrok,
  and point a repo's webhook at `/webhooks/github` (steps in the README).
  Open a PR — the worker reviews it and posts inline comments.
* **Opt-in integration test:** runs the real multi-pass review against a
  contrived SQL-injection diff (`tests/integration/test_reviewer_e2e.py`)
  and costs a few cents:

  ```bash
  AICR_RUN_INTEGRATION=1 ANTHROPIC_API_KEY=sk-ant-... pytest -m integration -q
  ```

You can also re-queue a review for any PR without waiting for a webhook:

```bash
curl -X POST localhost:8000/reviews/rerun \
  -H 'Content-Type: application/json' \
  -d '{"repo_full_name": "you/your-repo", "pr_number": 7}'
```
