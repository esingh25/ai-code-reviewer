"""GitLab webhook receiver.

GitLab's webhook protocol differs from GitHub's in two ways:

* Authentication is a plain shared token (``X-Gitlab-Token``), not an HMAC.
  We compare with ``hmac.compare_digest`` to avoid timing leaks, but the
  cryptographic story is weaker than GitHub's; treat as defense-in-depth.
* Event header is ``X-Gitlab-Event: Merge Request Hook`` and the payload
  uses ``object_attributes`` rather than ``pull_request``.

We translate the GitLab MR payload into the same internal queue shape the
GitHub webhook produces, plus a ``source: "gitlab"`` discriminator the
Celery worker reads to pick the right client.
"""

from __future__ import annotations

import hmac
import uuid
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Request, status

from app.config import get_settings
from app.observability.logging import (
    get_logger,
    reset_correlation_id,
    set_correlation_id,
)
from app.observability.metrics import webhook_total
from app.observability.ratelimit import WEBHOOK_RATE_LIMIT, limiter

logger = get_logger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

# Maps GitLab's ``object_attributes.action`` to the same labels the GitHub
# handler uses, so worker logs stay uniform.
_REVIEWABLE_ACTIONS: frozenset[str] = frozenset(
    {"open", "reopen", "update", "ready"}
)


@router.post("/gitlab", status_code=status.HTTP_202_ACCEPTED)
@limiter.limit(WEBHOOK_RATE_LIMIT)
async def gitlab_webhook(
    request: Request,
    x_gitlab_event: str = Header(..., alias="X-Gitlab-Event"),
    x_gitlab_token: Optional[str] = Header(default=None, alias="X-Gitlab-Token"),
) -> dict:
    """Receive a GitLab MR webhook.

    GitLab doesn't send a delivery ID header, so we mint one ourselves for
    correlation. (GitLab does include a ``X-Gitlab-Webhook-UUID`` on recent
    versions, but it's inconsistent — minting locally is more reliable.)
    """

    settings = get_settings()

    if not settings.gitlab_webhook_token:
        # Endpoint exists but is administratively disabled — reject so the
        # caller learns to configure it rather than silently doing nothing.
        webhook_total.labels(event="gitlab", status="rejected").inc()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="gitlab webhook not configured",
        )

    if not _verify_token(settings.gitlab_webhook_token, x_gitlab_token):
        webhook_total.labels(event="gitlab", status="rejected").inc()
        logger.warning("gitlab_webhook.rejected_bad_token")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="bad token")

    delivery_id = f"gitlab-{uuid.uuid4().hex[:12]}"
    cid_token = set_correlation_id(delivery_id)
    try:
        return await _handle(
            request=request,
            event=x_gitlab_event,
            delivery_id=delivery_id,
        )
    finally:
        reset_correlation_id(cid_token)


def _verify_token(expected: str, received: Optional[str]) -> bool:
    """Constant-time token equality, falsy on missing."""

    if not received:
        return False
    return hmac.compare_digest(expected, received)


async def _handle(*, request: Request, event: str, delivery_id: str) -> dict:
    if event != "Merge Request Hook":
        webhook_total.labels(event="gitlab", status="ignored").inc()
        return {"status": "ignored", "reason": f"unsupported event '{event}'"}

    payload = await request.json()
    attrs = payload.get("object_attributes") or {}
    action = attrs.get("action") or ""

    if action not in _REVIEWABLE_ACTIONS:
        webhook_total.labels(event="gitlab", status="ignored").inc()
        return {"status": "ignored", "reason": f"action '{action}' not reviewed"}

    description = attrs.get("description") or ""
    if "[skip review]" in description.lower():
        webhook_total.labels(event="gitlab", status="ignored").inc()
        return {"status": "ignored", "reason": "[skip review] tag present"}

    project = payload.get("project") or {}
    queue_payload = _to_queue_payload(payload, attrs, project, delivery_id)

    from app.tasks.celery_tasks import run_review

    task = run_review.delay(queue_payload)
    webhook_total.labels(event="gitlab", status="queued").inc()
    logger.info(
        "gitlab_webhook.queued",
        repo=queue_payload["repository"]["full_name"],
        mr=queue_payload["pull_request"]["number"],
        action=action,
        task_id=task.id,
    )
    return {
        "status": "queued",
        "delivery_id": delivery_id,
        "task_id": task.id,
        "repo": queue_payload["repository"]["full_name"],
        "mr": queue_payload["pull_request"]["number"],
        "action": action,
    }


def _to_queue_payload(
    payload: dict, attrs: dict, project: dict, delivery_id: str
) -> dict:
    """Translate a GitLab MR hook into the worker's queue shape.

    We keep the existing ``repository``/``pull_request`` keys for ergonomics
    (the worker can stay GitHub-shaped) and add ``source: "gitlab"`` so the
    worker knows which client to use.
    """

    user = payload.get("user") or {}
    return {
        "source": "gitlab",
        "action": attrs.get("action") or "",
        "repository": {
            "full_name": project.get("path_with_namespace") or "",
            "name": project.get("name") or "",
            "private": project.get("visibility") != "public",
        },
        "pull_request": {
            "number": attrs.get("iid") or 0,
            "title": attrs.get("title") or "",
            "body": attrs.get("description"),
            "head_sha": attrs.get("last_commit", {}).get("id") or "",
            "base_ref": attrs.get("target_branch") or "",
            "head_ref": attrs.get("source_branch") or "",
            "user_login": user.get("username") or "",
        },
        "delivery_id": delivery_id,
    }
