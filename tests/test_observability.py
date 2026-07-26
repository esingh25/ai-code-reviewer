"""Tests for Phase 4 observability surfaces: /health, /metrics, correlation IDs."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.observability.logging import (
    get_correlation_id,
    reset_correlation_id,
    set_correlation_id,
)


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


class TestHealth:
    def test_health_ok(self, client: TestClient) -> None:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"


class TestMetricsEndpoint:
    def test_returns_prometheus_format(self, client: TestClient) -> None:
        resp = client.get("/metrics")
        assert resp.status_code == 200
        assert "text/plain" in resp.headers["content-type"]
        body = resp.text
        # Our counters and histograms are registered at import time so they
        # always appear (even at zero) in the exposition format.
        assert "aicr_webhook_total" in body
        assert "aicr_review_total" in body
        assert "aicr_review_processing_seconds" in body

    def test_webhook_increments_counter(
        self, client: TestClient, pr_opened_payload, monkeypatch
    ) -> None:
        import hashlib
        import hmac
        import json

        class _FakeTask:
            id = "t1"

        from app.tasks import celery_tasks

        monkeypatch.setattr(celery_tasks.run_review, "delay", lambda _p: _FakeTask())

        secret = "test-secret"
        body = json.dumps(pr_opened_payload).encode()
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

        before = client.get("/metrics").text
        client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-metrics",
                "X-Hub-Signature-256": sig,
                "Content-Type": "application/json",
            },
        )
        after = client.get("/metrics").text

        # Prometheus exposition has one labeled-counter line per label set.
        # The "queued" sample for pull_request should appear in `after` and
        # have a higher value than in `before`.
        queued_line = 'aicr_webhook_total{event="pull_request",status="queued"}'
        assert queued_line in after
        before_val = _value_for(before, queued_line)
        after_val = _value_for(after, queued_line)
        assert after_val == before_val + 1


class TestCorrelationContextVar:
    def test_set_get_reset(self) -> None:
        assert get_correlation_id() is None
        token = set_correlation_id("abc-123")
        try:
            assert get_correlation_id() == "abc-123"
        finally:
            reset_correlation_id(token)
        assert get_correlation_id() is None


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _value_for(metrics_text: str, sample_prefix: str) -> float:
    """Return the value of the first metric line starting with ``sample_prefix``."""

    for line in metrics_text.splitlines():
        if line.startswith(sample_prefix):
            return float(line.rsplit(" ", 1)[1])
    return 0.0
