"""Prometheus metrics.

These counters and histograms are incremented inline from the webhook handler
and the Celery task. ``/metrics`` exposes them in the Prometheus text format
so a scraper (or Grafana Agent) can pull them.

**Multi-process note.** ``prometheus_client``'s default in-memory registry
works for a single uvicorn worker. For a multi-worker deployment, set
``PROMETHEUS_MULTIPROC_DIR`` and switch to ``MultiProcessCollector`` — out of
scope for Phase 4 but called out so it's obvious where to extend.
"""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

# --------------------------------------------------------------------------- #
# Metric definitions
# --------------------------------------------------------------------------- #

webhook_total = Counter(
    "aicr_webhook_total",
    "GitHub webhook deliveries received.",
    labelnames=("event", "status"),  # event=pull_request|ping|other, status=queued|ignored|rejected
)

review_total = Counter(
    "aicr_review_total",
    "PR reviews completed end-to-end.",
    labelnames=("severity",),
)

review_failed_total = Counter(
    "aicr_review_failed_total",
    "PR reviews that errored mid-pipeline.",
)

review_processing_seconds = Histogram(
    "aicr_review_processing_seconds",
    "End-to-end review pipeline latency.",
    # Buckets tuned for the range we expect (a few seconds for tiny PRs,
    # up to a couple of minutes for large multi-pass reviews).
    buckets=(1, 2, 5, 10, 20, 30, 60, 120, 240),
)


# --------------------------------------------------------------------------- #
# /metrics rendering
# --------------------------------------------------------------------------- #


def render_metrics() -> tuple[bytes, str]:
    """Return (body, content_type) for the ``/metrics`` endpoint."""

    return generate_latest(), CONTENT_TYPE_LATEST
