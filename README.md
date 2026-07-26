# AI Code Reviewer

An AI-powered GitHub PR review assistant for teams that want a fast second
opinion on every pull request. It listens for `pull_request` webhooks,
fetches the diff, runs a multi-pass Claude review (security → architecture →
quality), and posts structured inline comments back to the PR — so human
reviewers spend their time on design, not on spotting the leaked credential
on line 12.

> **Status:** All four phases complete, plus a React dashboard — GitHub
> webhook with HMAC + rate limiting (`app/webhooks/github.py`),
> structured-diff parsing (`app/github_client/diff_parser.py`), multi-pass
> Claude review engine (`app/ai/reviewer.py`), inline comment posting,
> Celery async pipeline with retries (`app/tasks/celery_tasks.py`), Postgres
> persistence via Alembic migrations (`alembic/`), review/feedback REST API
> (`app/api/`), structured logging with correlation IDs, Prometheus metrics
> (`app/observability/`), and a Vite + React + TS dashboard (`frontend/`).

## Sample output

What the worker posts on a PR (this is real output of the markdown renderer
in `app/github_client/client.py` — reproduce it locally with zero API keys
via `python demo_offline.py`; full walkthrough in [DEMO.md](DEMO.md)):

```markdown
## AI Code Review — 🟠 **MAJOR**

Significant issues to address before merging. 2 comment(s) across security,
architecture, and quality passes.

- Login now hashes with bcrypt; log line leaks the username at INFO level.
- Change is well-scoped to the auth module.
- New helper lacks type hints.

<sub>Reviewed by `claude-sonnet-4-6`. This is an automated review; treat it
as a second opinion, not a gate.</sub>
```

Each finding also lands as an inline comment on the changed line, with a
GitHub ```suggestion block the author can commit in one click.

## Architecture

```
   GitHub                FastAPI                  Celery worker            Claude API
  ───────              ─────────              ────────────────           ─────────────
  webhook  ──────►   /webhooks/github  ──►   run_review.delay()  ──►   3-pass review
                     (HMAC verified)         (Redis-backed)             (security /
                                                                        architecture /
                                                                        quality)
                                                     │
                                                     ▼
                                              Postgres (PRReview,
                                              ReviewComment, Feedback)
                                                     │
                                                     ▼
                                              GitHub Pulls Review API
                                              (inline comments)
```

Deep dive — module responsibilities, the merge algorithm, chunking strategy,
failure-handling matrix, and design decisions — in
[ARCHITECTURE.md](ARCHITECTURE.md).

## Tech stack

| Layer            | Choice                              |
|------------------|-------------------------------------|
| API              | FastAPI + Uvicorn                   |
| Webhooks         | `X-Hub-Signature-256` HMAC verified |
| GitHub client    | PyGithub + raw-diff via httpx       |
| Diff parsing     | `unidiff`                           |
| AI               | Anthropic SDK · `claude-sonnet-4-6` |
| Async jobs       | Celery + Redis                      |
| Persistence      | PostgreSQL via SQLAlchemy 2.0       |
| Observability    | structlog · Prometheus · slowapi    |
| Container        | Docker + docker-compose             |
| CI               | GitHub Actions                      |

## Quick start

```bash
git clone https://github.com/esingh25/ai-code-reviewer.git
cd ai-code-reviewer
cp .env.example .env       # fill in real secrets
docker compose up --build  # api + worker + db + redis
```

For local dev without Docker:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export $(cat .env | xargs)
uvicorn app.main:app --reload
```

No secrets yet? `python demo_offline.py` runs the parser + review-merge +
comment-rendering pipeline offline, and `pytest -q` runs the whole suite —
neither needs a single real credential.

### Pointing GitHub at your dev box

1. In your repo: **Settings → Webhooks → Add webhook**.
2. Payload URL: e.g. `https://<your-ngrok-id>.ngrok.app/webhooks/github`
3. Content type: `application/json`
4. Secret: same value as `GITHUB_WEBHOOK_SECRET` in `.env`.
5. Events: **Let me select individual events → Pull requests**.

A `ping` event arrives on save; the server replies `{"status": "pong"}`.

## API reference

Routes live in `app/api/reviews.py`, `app/api/generate.py`, and
`app/webhooks/github.py`; request/response models in
`app/models/schemas.py`. Interactive docs at `/docs` (FastAPI's built-in
OpenAPI UI) once the server is running.

| Method + path | Purpose | Returns |
|---|---|---|
| `POST /webhooks/github` | GitHub entry point; HMAC-verified, rate-limited (120/min/IP) | `202` `{status, task_id, repo, pr}` |
| `GET /reviews/{review_id}` | One stored review with its inline comments | `200` `StoredReview`, `404` if missing |
| `GET /reviews?repo=o/r&pr=&limit=` | Newest-first review list (per PR, or repo-wide) | `200` `[StoredReview]` |
| `GET /repos` | Repos with ≥1 review, counts + last activity (dashboard dropdown) | `200` `[RepoStat]` |
| `GET /stats?repo=o/r&days=30` | Severity-by-day (zero-filled) + category mix in one round trip | `200` `RepoStats` |
| `POST /reviews/rerun` | Re-queue a review: `{repo_full_name, pr_number}` | `202` `{status, task_id}` |
| `POST /feedback` | 👍/👎 a comment: `{comment_id, rating: ±1, note?}` | `201`, `404` on bad id, `400` on bad rating |
| `POST /pr-description` | Claude-suggested PR description (sync, no persistence) | `200` `{title, summary, changes, testing_notes}` |
| `GET /health` · `GET /metrics` | Liveness · Prometheus exposition | `200` |

Example — `GET /reviews/1` (captured from the running app; full body and a
`GET /stats` example in [DEMO.md](DEMO.md)):

```json
{
  "id": 1,
  "repo_full_name": "octocat/hello-world",
  "pr_number": 42,
  "severity": "major",
  "model_version": "claude-sonnet-4-6",
  "processing_time_ms": 41876,
  "comments": [
    {
      "id": 1,
      "file": "app/auth.py",
      "line": 12,
      "category": "security",
      "severity": "major",
      "message": "Logging the username on every successful login writes PII into app logs; log a stable user id instead.",
      "suggestion": "        log.info(\"login ok for user_id=%s\", user.id)"
    }
  ]
}
```

## Project layout

```
ai-code-reviewer/
├── app/
│   ├── main.py                FastAPI app factory + /health + /metrics
│   ├── config.py              Settings (pydantic-settings)
│   ├── webhooks/github.py     POST /webhooks/github (HMAC verified)
│   ├── github_client/
│   │   ├── client.py          PR fetch + review posting + comment markdown
│   │   └── diff_parser.py     Unified-diff → structured ParsedDiff
│   ├── ai/                    prompts, context builder + chunking, reviewer
│   ├── api/                   reviews/stats/feedback + pr-description routes
│   ├── models/schemas.py      Pydantic models shared across layers
│   ├── db/                    SQLAlchemy engine, ORM models, repository
│   ├── observability/         structlog + correlation ids, Prometheus, slowapi
│   └── tasks/celery_tasks.py  run_review job: retries, persist-then-post
├── tests/                     11 test modules + fixtures (see below)
├── frontend/                  Vite + React + TS dashboard
├── alembic/                   Migrations (baseline 0001_initial_schema)
├── demo_offline.py            Zero-key runnable demo (see DEMO.md)
├── ARCHITECTURE.md · DEMO.md
├── Dockerfile · docker-compose.yml · pyproject.toml
└── .github/workflows/ci.yml
```

## Tests

```bash
pytest -q          # → 70 passed, 1 skipped (opt-in live-API test)
```

Unit + integration coverage across the webhook (signature verify, event
routing), diff parser, context builder/chunking, reviewer merge logic,
Celery task wiring, repository layer, stats aggregation, API endpoints, and
observability — see `tests/`. Env vars are seeded in `tests/conftest.py`, so
the suite needs no real secrets. Lint config (ruff) lives in
`pyproject.toml`; CI runs ruff + pytest on every PR and push to main.

The opt-in end-to-end test hits the real Claude API on a contrived
SQL-injection diff (costs a few cents):

```bash
AICR_RUN_INTEGRATION=1 ANTHROPIC_API_KEY=sk-ant-... pytest -m integration -q
```

## Dashboard

A React + Vite + TypeScript dashboard lives in `frontend/`. It hits
`GET /repos`, `GET /reviews?repo=...`, and `GET /stats?repo=...` to render
review history, a stacked-area severity-over-time chart (Recharts), and a
category breakdown per repo.

```bash
cd frontend
npm install
npm run dev   # http://localhost:5173 — calls the API on :8000 (dev CORS allows it)
```

## Key design decisions

* **Multi-pass over single-prompt.** Narrow rubrics improve precision — a
  "minor" on a security-only rubric means something. Passes run in parallel
  (`asyncio.gather`), so latency is one round trip. Cost: 3x API calls.
* **Structured outputs.** Each pass gets a JSON schema via
  `output_config.format`; the API enforces the shape, so no
  markdown-fence-stripping fallbacks.
* **Celery over threading.** Jobs survive worker crashes (acks-late),
  transient Anthropic/GitHub failures retry with exponential backoff.
* **Persist before posting.** A review is saved to Postgres before GitHub
  posting is attempted — a 422 (force-pushed lines) can't lose the review.
* **`model_version` on every row.** Reproducibility and regression hunting
  when the Claude model is bumped.

More in [ARCHITECTURE.md](ARCHITECTURE.md).

## Roadmap

- [x] **Phase 1** — webhook receiver with HMAC verification, PR fetch,
      unified-diff → structured per-hunk parser.
- [x] **Phase 2** — multi-pass Claude reviewer with per-file chunking for
      oversized diffs, inline comment posting with severity badges.
- [x] **Phase 3** — Celery pipeline, Postgres history, review/feedback API;
      webhook returns 202 + task id.
- [x] **Phase 4** — rate limiting, correlation-id logging, Prometheus
      metrics, Alembic migrations, opt-in live-API e2e test, CI.
- [ ] GitLab support — MR webhook + client adapters exist
      (`app/webhooks/gitlab.py`, `app/gitlab_client/client.py`) and the
      worker routes on `source`; the GitLab router is not yet mounted in
      `app/main.py`.
