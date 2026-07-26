# AI Code Reviewer

An AI-powered GitHub PR review assistant. Listens for `pull_request` webhooks,
fetches the PR diff, runs a multi-pass Claude review (security → architecture →
quality), and posts structured inline comments back to the PR.

> **Status:** All four phases complete, plus a small React dashboard —
> GitHub webhook with HMAC + rate limiting, structured-diff parsing,
> multi-pass Claude review engine, inline comment posting, Celery async
> pipeline with retries, Postgres persistence via Alembic migrations,
> review/feedback REST API, structured logging with correlation IDs,
> Prometheus metrics, opt-in end-to-end test against the real Claude API,
> and a Vite + React + TypeScript dashboard for review history, severity
> trends, and category breakdowns per repo.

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

## Tech stack

| Layer            | Choice                              |
|------------------|-------------------------------------|
| API              | FastAPI + Uvicorn                   |
| Webhooks         | `X-Hub-Signature-256` HMAC verified |
| GitHub client    | PyGithub + raw-diff via httpx       |
| Diff parsing     | `unidiff`                            |
| AI               | Anthropic SDK · `claude-sonnet-4-6` |
| Async jobs       | Celery + Redis                      |
| Persistence      | PostgreSQL via SQLAlchemy 2.0       |
| Observability    | structlog · Prometheus · slowapi    |
| Container        | Docker + docker-compose             |
| CI               | GitHub Actions                      |

## Quick start

```bash
git clone <this repo>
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

### Pointing GitHub at your dev box

1. In your repo: **Settings → Webhooks → Add webhook**.
2. Payload URL: e.g. `https://<your-ngrok-id>.ngrok.app/webhooks/github`
3. Content type: `application/json`
4. Secret: same value as `GITHUB_WEBHOOK_SECRET` in `.env`.
5. Events: **Let me select individual events → Pull requests**.

A `ping` event arrives on save; the server replies `{"status": "pong"}`.

## Project layout

```
ai-code-reviewer/
├── app/
│   ├── main.py                FastAPI app factory + /health
│   ├── config.py              Settings (pydantic-settings)
│   ├── webhooks/github.py     POST /webhooks/github (HMAC verified)
│   ├── github_client/
│   │   ├── client.py          PR/commits/comments fetch (PyGithub + httpx)
│   │   └── diff_parser.py     Unified-diff → structured ParsedDiff
│   ├── ai/                    Phase 2 — prompts, context, reviewer
│   ├── models/schemas.py      Pydantic models shared across layers
│   ├── db/                    Phase 3 — SQLAlchemy engine + ORM
│   └── tasks/celery_tasks.py  Phase 3 — review job queue
├── tests/
│   ├── conftest.py
│   ├── test_webhook.py        signature verify + event routing
│   ├── test_diff_parser.py    structured diff output
│   └── fixtures/              sample diff + PR payload
├── frontend/                 Vite + React + TS dashboard (stretch goal)
├── alembic/                  Migrations (baseline 0001_initial_schema)
├── Dockerfile · docker-compose.yml · pyproject.toml · alembic.ini
└── .github/workflows/ci.yml
```

## Tests

```bash
pytest -q
```

Test envvars are seeded in `tests/conftest.py`, so the suite runs with no
real secrets configured.

To run the opt-in integration test (real Anthropic API call, costs a few cents):

```bash
AICR_RUN_INTEGRATION=1 ANTHROPIC_API_KEY=sk-ant-... pytest -m integration -q
```

## Dashboard

A small React + Vite + TypeScript dashboard lives in `frontend/`. It hits
the FastAPI `GET /repos`, `GET /reviews?repo=...`, and `GET /stats?repo=...`
endpoints to render review history, a stacked-area severity-over-time chart
(via Recharts), and a categories bar chart per repo.

```bash
cd frontend
npm install
npm run dev   # http://localhost:5173 — proxies to the API on :8000
```

CORS for `http://localhost:5173` is enabled on the backend in
`APP_ENV=development`; production should serve the static `dist/` output
from the same origin as the API.

## Roadmap

- [x] **Phase 1 — GitHub integration.** Webhook receiver with HMAC verification,
      PR fetch via PyGithub, unified-diff → structured per-hunk parser.
- [x] **Phase 2 — AI review engine.** Multi-pass Claude reviewer
      (security / architecture / quality) running in parallel via
      `asyncio.gather`. Structured outputs via `output_config.format` so the
      JSON shape is API-enforced. Per-file chunking for oversized diffs.
      Inline comment posting (line + side) and top-level summary with severity
      badge.
- [x] **Phase 3 — Async + persistence.** Celery job pipeline (Redis broker,
      acks-late, exponential backoff on Anthropic/GitHub transient failures).
      Postgres review history with `model_version` and `processing_time_ms`
      on every row. `GET /reviews/{review_id}`, `GET /reviews?repo=&pr=`,
      `POST /feedback`. Webhook returns 202 with the Celery task id and the
      pipeline runs out-of-band.
- [x] **Phase 4 — Production hardening.** Rate limiting on the webhook
      (slowapi, 120/min per IP), structured logging via structlog with a
      `correlation_id` contextvar propagated from `X-GitHub-Delivery` through
      the Celery task and every log line it emits. Prometheus `/metrics`
      with counters for webhook receipts and review outcomes plus a
      histogram for end-to-end review latency. Alembic baseline migration
      (`alembic upgrade head` runs before the API in docker-compose).
      Opt-in integration test (`AICR_RUN_INTEGRATION=1`) that runs the full
      multi-pass review against the real Claude API on a contrived
      SQL-injection diff. CI workflow runs ruff + pytest on every push and
      publishes the Docker image to GHCR on merge to main.

## Key design decisions

* **Why multi-pass prompting (Phase 2).** Each pass has a narrower lens, which
  improves precision (a "minor" rating on a security rubric is dangerous) and
  caches better across re-reviews. Tradeoff: more API calls per PR. We accept
  the cost for quality.
* **Why Celery over threading (Phase 3).** Reliability (jobs survive worker
  crashes), retries with backoff (GitHub + Anthropic 5xx and rate limits are
  routine), and observability (per-task latency histograms for free).
* **Why we store `model_version` in `pr_reviews` (Phase 3).** Reproducibility
  and regression hunting when we bump Claude model versions.
* **Diffs that exceed the context window (Phase 2).** We'll chunk per-file and
  fan out passes over chunks, then merge. Files that exceed the per-file budget
  on their own get summarized.
