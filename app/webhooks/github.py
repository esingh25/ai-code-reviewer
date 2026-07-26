"""GitHub webhook receiver.

Responsibilities:

* Verify the ``X-Hub-Signature-256`` HMAC so we only act on payloads GitHub
  signed with our shared secret.
* Recognize the PR events that should trigger a review.
* Hand the parsed event off for processing. In Phase 1 we call into the
  GitHub client synchronously; Phase 3 will replace this with a Celery
  ``.delay()`` so the HTTP request returns immediately.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Request, status

from app.config import get_settings
from app.models.schemas import PullRequestEvent
from app.observability.logging import (
    get_logger,
    reset_correlation_id,
    set_correlation_id,
)
from app.observability.metrics import webhook_total
from app.observability.ratelimit import WEBHOOK_RATE_LIMIT, limiter

logger = get_logger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

# Events we currently react to. ``review_requested`` is the explicit ask;
# ``opened`` / ``reopened`` / ``synchronize`` (new commits) / ``ready_for_review``
# cover the cases where the author probably wants automated feedback on every push.
REVIEWABLE_ACTIONS: frozenset[str] = frozenset(
    {"opened", "reopened", "synchronize", "ready_for_review", "review_requested"}
)


def verify_signature(secret: str, payload: bytes, signature_header: Optional[str]) -> bool:
    """Constant-time verification of a GitHub webhook signature.

    GitHub sends ``X-Hub-Signature-256: sha256=<hex>`` where ``<hex>`` is the
    HMAC-SHA256 of the raw request body keyed by the shared secret. We compare
    with ``hmac.compare_digest`` to avoid timing attacks.

    Returns False on any malformed or missing input rather than raising — the
    caller turns that into a 401.
    """

    if not signature_header or not signature_header.startswith("sha256="):
        return False

    received = signature_header.removeprefix("sha256=")
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(received, expected)


@router.post("/github", status_code=status.HTTP_202_ACCEPTED)
@limiter.limit(WEBHOOK_RATE_LIMIT)
async def github_webhook(
    request: Request,
    x_github_event: str = Header(..., alias="X-GitHub-Event"),
    x_github_delivery: str = Header(..., alias="X-GitHub-Delivery"),
    x_hub_signature_256: Optional[str] = Header(default=None, alias="X-Hub-Signature-256"),
) -> dict:
    """Receive a GitHub webhook.

    We must read the raw body **before** parsing JSON so the HMAC is computed
    over the exact bytes GitHub signed. Re-serializing a parsed dict would
    produce a different byte sequence and the signature check would fail.
    """

    settings = get_settings()
    raw_body = await request.body()

    # Tag every downstream log call in this request with the GitHub delivery
    # id so traces from rejected/queued/duplicate deliveries stay correlated.
    cid_token = set_correlation_id(x_github_delivery)
    try:
        return await _handle(
            raw_body=raw_body,
            secret=settings.github_webhook_secret,
            x_github_event=x_github_event,
            x_github_delivery=x_github_delivery,
            x_hub_signature_256=x_hub_signature_256,
            request=request,
        )
    finally:
        reset_correlation_id(cid_token)


async def _handle(
    *,
    raw_body: bytes,
    secret: str,
    x_github_event: str,
    x_github_delivery: str,
    x_hub_signature_256: Optional[str],
    request: Request,
) -> dict:
    if not verify_signature(secret, raw_body, x_hub_signature_256):
        webhook_total.labels(event=x_github_event or "unknown", status="rejected").inc()
        logger.warning("webhook.rejected_bad_signature")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="bad signature")

    # ``ping`` is GitHub's initial handshake when the webhook is first registered.
    if x_github_event == "ping":
        webhook_total.labels(event="ping", status="queued").inc()
        return {"status": "pong", "delivery_id": x_github_delivery}

    if x_github_event != "pull_request":
        # Acknowledge so GitHub doesn't retry, but do nothing else.
        webhook_total.labels(event=x_github_event, status="ignored").inc()
        return {"status": "ignored", "reason": f"unsupported event '{x_github_event}'"}

    payload = await _safe_json(request, raw_body)
    event = _parse_pr_event(payload, delivery_id=x_github_delivery)

    if event.action not in REVIEWABLE_ACTIONS:
        webhook_total.labels(event="pull_request", status="ignored").inc()
        return {"status": "ignored", "reason": f"action '{event.action}' not reviewed"}

    if event.pull_request.body and "[skip review]" in event.pull_request.body.lower():
        webhook_total.labels(event="pull_request", status="ignored").inc()
        return {"status": "ignored", "reason": "[skip review] tag present"}

    # Enqueue the review job. We do this via a lazy import to keep the
    # webhook module testable without spinning up a Celery broker — tests
    # monkeypatch ``run_review.delay``. The import is also lazy so importing
    # the FastAPI app doesn't force Celery / Redis configuration to be valid.
    from app.tasks.celery_tasks import run_review

    task = run_review.delay(event.model_dump())
    webhook_total.labels(event="pull_request", status="queued").inc()
    logger.info(
        "webhook.queued",
        repo=event.repository.full_name,
        pr=event.pull_request.number,
        action=event.action,
        task_id=task.id,
    )
    return {
        "status": "queued",
        "delivery_id": x_github_delivery,
        "task_id": task.id,
        "repo": event.repository.full_name,
        "pr": event.pull_request.number,
        "action": event.action,
    }


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


async def _safe_json(request: Request, raw_body: bytes) -> dict:
    """Parse JSON without re-reading the request body."""

    import json

    try:
        return json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("webhook.malformed_body", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="invalid JSON"
        ) from exc


def _parse_pr_event(payload: dict, *, delivery_id: str) -> PullRequestEvent:
    """Lift the bits of the PR payload our pipeline needs.

    GitHub's payload nests the PR body, head/base refs, and author under
    ``pull_request``; we flatten just enough to feed downstream code without
    coupling every layer to GitHub's exact schema.
    """

    pr = payload.get("pull_request") or {}
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    user = pr.get("user") or {}

    try:
        return PullRequestEvent(
            action=payload["action"],
            repository=payload["repository"],
            pull_request={
                "number": pr["number"],
                "title": pr.get("title", ""),
                "body": pr.get("body"),
                "head_sha": head.get("sha", ""),
                "base_ref": base.get("ref", ""),
                "head_ref": head.get("ref", ""),
                "user_login": user.get("login", ""),
            },
            delivery_id=delivery_id,
        )
    except (KeyError, TypeError) as exc:
        logger.warning("webhook.malformed_pr_payload", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="missing PR fields"
        ) from exc
