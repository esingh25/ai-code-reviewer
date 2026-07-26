"""Tests for the GitHub webhook receiver.

We exercise:
* HMAC verification (good signature, bad signature, missing header).
* The ``ping`` handshake event.
* Routing of supported and ignored ``pull_request`` actions.
* The ``[skip review]`` opt-out tag.
"""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.webhooks.github import verify_signature

SECRET = "test-secret"  # matches conftest.py


def _sig(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


# --------------------------------------------------------------------------- #
# verify_signature
# --------------------------------------------------------------------------- #


class TestVerifySignature:
    def test_accepts_good_signature(self) -> None:
        body = b'{"hello":"world"}'
        assert verify_signature(SECRET, body, _sig(body)) is True

    def test_rejects_bad_signature(self) -> None:
        body = b'{"hello":"world"}'
        assert verify_signature(SECRET, body, "sha256=" + "0" * 64) is False

    def test_rejects_missing_header(self) -> None:
        assert verify_signature(SECRET, b"{}", None) is False

    def test_rejects_wrong_prefix(self) -> None:
        body = b"{}"
        # md5 prefix instead of sha256
        bad = "md5=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        assert verify_signature(SECRET, body, bad) is False

    def test_rejects_modified_body(self) -> None:
        original = b'{"a":1}'
        tampered = b'{"a":2}'
        assert verify_signature(SECRET, tampered, _sig(original)) is False


# --------------------------------------------------------------------------- #
# /webhooks/github route
# --------------------------------------------------------------------------- #


class TestWebhookRoute:
    def test_rejects_bad_signature(self, client: TestClient, pr_opened_payload: dict) -> None:
        body = json.dumps(pr_opened_payload).encode()
        resp = client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-1",
                "X-Hub-Signature-256": "sha256=" + "0" * 64,
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 401

    def test_ping_handshake(self, client: TestClient) -> None:
        body = b'{"zen":"hello"}'
        resp = client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Event": "ping",
                "X-GitHub-Delivery": "deliv-ping",
                "X-Hub-Signature-256": _sig(body),
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 202
        assert resp.json()["status"] == "pong"

    def test_ignores_unsupported_event(self, client: TestClient) -> None:
        body = b'{"something":"else"}'
        resp = client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Event": "issues",
                "X-GitHub-Delivery": "deliv-2",
                "X-Hub-Signature-256": _sig(body),
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 202
        assert resp.json()["status"] == "ignored"

    def test_accepts_pr_opened(
        self, client: TestClient, pr_opened_payload: dict, monkeypatch
    ) -> None:
        # Stub out the Celery enqueue so we don't need a live broker.
        captured: dict = {}

        class _FakeTask:
            id = "fake-task-id"

        def fake_delay(payload):
            captured["payload"] = payload
            return _FakeTask()

        from app.tasks import celery_tasks

        monkeypatch.setattr(celery_tasks.run_review, "delay", fake_delay)

        body = json.dumps(pr_opened_payload).encode()
        resp = client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-3",
                "X-Hub-Signature-256": _sig(body),
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 202
        data = resp.json()
        assert data["status"] == "queued"
        assert data["task_id"] == "fake-task-id"
        assert data["repo"] == "octocat/hello-world"
        assert data["pr"] == 42
        assert data["action"] == "opened"
        # Verify the payload Celery would have received carries what the
        # worker needs.
        assert captured["payload"]["pull_request"]["number"] == 42
        assert captured["payload"]["delivery_id"] == "deliv-3"

    def test_skips_when_skip_review_tag_present(
        self, client: TestClient, pr_opened_payload: dict
    ) -> None:
        pr_opened_payload["pull_request"]["body"] = "Tiny doc fix. [skip review]"
        body = json.dumps(pr_opened_payload).encode()
        resp = client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-4",
                "X-Hub-Signature-256": _sig(body),
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 202
        assert resp.json()["status"] == "ignored"

    def test_ignores_unsupported_pr_action(
        self, client: TestClient, pr_opened_payload: dict
    ) -> None:
        pr_opened_payload["action"] = "labeled"
        body = json.dumps(pr_opened_payload).encode()
        resp = client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-5",
                "X-Hub-Signature-256": _sig(body),
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 202
        assert resp.json()["status"] == "ignored"
        assert "labeled" in resp.json()["reason"]
