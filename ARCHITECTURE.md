# Architecture

How a `pull_request` webhook becomes inline review comments, and why each
piece is shaped the way it is. File paths below are real — every claim here
is traceable to code in this repo.

## Request lifecycle

```
GitHub ──POST──► /webhooks/github        app/webhooks/github.py
                 │  1. HMAC-verify X-Hub-Signature-256 over the RAW body
                 │  2. filter to REVIEWABLE_ACTIONS (opened / reopened /
                 │     synchronize / ready_for_review / review_requested)
                 │  3. honor "[skip review]" in the PR body
                 │  4. run_review.delay(event) → 202 {task_id}
                 ▼
Celery worker    app/tasks/celery_tasks.py  (Redis broker, acks-late)
                 │  5. GitHubClient.collect_pr_context()   app/github_client/client.py
                 │     - PR metadata via PyGithub
                 │     - raw unified diff via httpx (vnd.github.v3.diff)
                 │     - parse_unified_diff() → ParsedDiff   app/github_client/diff_parser.py
                 │  6. review_pr(ctx)                        app/ai/reviewer.py
                 │     - build_prompt_payloads()             app/ai/context_builder.py
                 │     - 3 passes in parallel (asyncio.gather):
                 │       security(high) / architecture(medium) / quality(medium)
                 │     - structured outputs: output_config.format = json_schema
                 │     - _merge(): dedupe comments, worst-severity verdict
                 │  7. save_review() BEFORE posting            app/db/repository.py
                 │  8. post_review() → GitHub Pulls Review API app/github_client/client.py
                 ▼
Dashboard ◄──── GET /reviews, /repos, /stats   app/api/reviews.py → frontend/
```

## Module responsibilities

| Module | Responsibility |
|---|---|
| `app/main.py` | App factory; mounts routers, CORS (dev only), slowapi middleware, `/health`, `/metrics` |
| `app/config.py` | `pydantic-settings` `Settings`; the only module that reads the environment |
| `app/webhooks/github.py` | HMAC verification (`hmac.compare_digest`), event filtering, enqueue |
| `app/webhooks/gitlab.py` | GitLab MR → same queue shape, `X-Gitlab-Token` check (adapter scaffolding; router not yet mounted in `app/main.py`) |
| `app/github_client/client.py` | `PRContext` assembly; posting reviews with modern `line`+`side` schema; markdown rendering of comments |
| `app/github_client/diff_parser.py` | unidiff-backed unified-diff → `ParsedDiff` (files → hunks → typed lines) |
| `app/ai/context_builder.py` | Prompt rendering + per-file chunking (chars/4 token estimate, 120k-token diff budget) |
| `app/ai/prompts.py` | Per-pass system prompts + the JSON schema handed to `output_config.format` |
| `app/ai/reviewer.py` | Parallel 3-pass execution, refusal/malformed-response handling, merge + severity ranking |
| `app/ai/pr_description.py` | One-pass "Claude as author" generation for `POST /pr-description` |
| `app/tasks/celery_tasks.py` | The `run_review` task: retries, timing, persist-then-post ordering |
| `app/db/models.py` | `pr_reviews` → `review_comments` → `feedback` ORM tables |
| `app/db/repository.py` | Session-in, no-commit query/insert helpers used by both worker and API |
| `app/api/reviews.py` | Read endpoints, `/stats` aggregation, `/reviews/rerun`, `/feedback` |
| `app/api/generate.py` | `POST /pr-description` (synchronous, no persistence) |
| `app/observability/` | structlog config + correlation-id contextvar, Prometheus metrics, slowapi limiter |
| `alembic/` | Migrations; baseline `20260101_0000_0001_initial_schema.py` |
| `frontend/` | Vite + React + TS dashboard (Recharts) over `/repos`, `/reviews`, `/stats` |

## The multi-pass review engine

Three independent passes — security, architecture, quality — each with its
own system prompt (`app/ai/prompts.py`) and effort level (security gets
`high`; the others `medium` to keep per-PR cost predictable). They run
concurrently via `asyncio.gather`, so wall-clock latency is one round trip,
not three.

Key properties (`app/ai/reviewer.py`):

* **API-enforced JSON.** Each pass sets `output_config.format` to a JSON
  schema derived from `ReviewResult`, so parsing is `json.loads`, not
  markdown-fence scraping. Malformed or refused responses degrade to an
  empty pass result instead of failing the review.
* **Partial-failure tolerance.** A single failed pass is logged and skipped;
  only if *every* pass fails does the merged result say so.
* **Merging.** Comments are concatenated and deduped on
  `(file, line, category, message)`. The PR-level verdict is the *worst
  severity actually observed in a comment* — per-pass self-reported
  severities are not trusted, because each pass only sees its own category.
* **Test seam.** `review_pr_with_caller` accepts an injected pass-runner so
  tests (and the offline demo in `DEMO.md`) exercise the real merge/stitch
  logic without an Anthropic client.

## Chunking oversized diffs

`app/ai/context_builder.py` estimates tokens at chars/4 and splits the diff
at file boundaries once a 120k-token budget is crossed. Files are never
split mid-file (that would force deduplicating line-number comments across
chunks). Each chunk goes through all three passes; the merge step combines
everything. A single oversized file gets its own chunk regardless of budget.

## Persistence model

```
pr_reviews (id, repo_full_name, pr_number, head_sha, summary, severity,
            model_version, processing_time_ms, created_at)
   └── review_comments (file, line, category, severity, message, suggestion)
          └── feedback (rating ±1, note, created_at)
```

`model_version` and `processing_time_ms` are stored on every review row so a
behavior change can be attributed to a model bump, and latency regressions
show up in the data (`app/db/models.py`). The worker persists the review
*before* posting to GitHub — a failed post never loses a review
(`app/tasks/celery_tasks.py`).

## Failure handling

| Failure | Behavior | Where |
|---|---|---|
| Bad webhook signature | 401, `webhook_total{status="rejected"}` | `app/webhooks/github.py` |
| Anthropic / GitHub 5xx or rate limit | Celery autoretry, exponential backoff + jitter, max 3, cap 300s | `app/tasks/celery_tasks.py` |
| One Claude pass fails/refuses | Pass skipped, review continues | `app/ai/reviewer.py` |
| Inline comment 422 (force-push moved lines) | Fallback `post_summary_comment`; review already saved | `app/tasks/celery_tasks.py` |
| Worker crash mid-job | `task_acks_late=True` → job re-delivered | `app/tasks/celery_tasks.py` |
| Terminal task failure | `review_failed_total` counter (fires once, not per retry) | `app/tasks/celery_tasks.py` |

## Observability

* **Correlation IDs** — `X-GitHub-Delivery` is bound to a contextvar in the
  webhook and re-bound inside the Celery task, so every structlog line from
  one delivery shares a `correlation_id` (`app/observability/logging.py`).
* **Metrics** — `/metrics` exposes `aicr_webhook_total{event,status}`,
  `aicr_review_total{severity}`, `aicr_review_failed_total`, and the
  `aicr_review_processing_seconds` histogram (`app/observability/metrics.py`).
* **Rate limiting** — slowapi, 120/min per client IP on both webhook routes
  (`app/observability/ratelimit.py`).

## Design decisions

* **Multi-pass over single-prompt.** A narrower rubric per pass improves
  precision — a "minor" verdict from a security-only rubric means something.
  Cost: 3x API calls per PR. Accepted for review quality.
* **Celery over threads.** Jobs survive crashes (acks-late), retries with
  backoff are declarative, and per-task latency metrics come for free.
* **Persist-then-post.** The DB is the source of truth; GitHub posting is
  best-effort delivery of it.
* **Sync SQLAlchemy under FastAPI.** Handlers are sync `def`s, so FastAPI
  runs them in its threadpool — no async-engine complexity for a read-mostly
  API (`app/api/reviews.py`).
* **Raw-diff fetch outside PyGithub.** PyGithub only exposes per-file
  patches; the reviewer wants one unified diff, fetched via
  `application/vnd.github.v3.diff` with redirect-following
  (`app/github_client/client.py`).
