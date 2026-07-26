"""Generative endpoints — Claude as author, not reviewer.

Currently just :func:`POST /pr-description`. Kept separate from
``reviews.py`` because the surface is conceptually different (synchronous,
no DB persistence, no GitHub posting — the caller decides what to do with
the suggested description).
"""

from __future__ import annotations

import anthropic
from fastapi import APIRouter, HTTPException, status

from app.ai.pr_description import generate_pr_description
from app.github_client.client import GitHubClient
from app.models.schemas import PRDescription, PRDescriptionRequest
from app.observability.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(tags=["generate"])


@router.post(
    "/pr-description",
    response_model=PRDescription,
    status_code=status.HTTP_200_OK,
)
async def suggest_pr_description(payload: PRDescriptionRequest) -> PRDescription:
    """Return a suggested PR description for an existing PR.

    Synchronous — the caller waits for Claude. Reasonable here because:
    * It's a one-pass call (~5-15s typical).
    * The caller (an IDE plugin, a chat bot, the dashboard) is interactive
      and needs the answer to render.
    Posting the suggestion back to GitHub is the caller's choice, not ours.
    """

    gh = GitHubClient()
    try:
        ctx = gh.collect_pr_context(payload.repo_full_name, payload.pr_number)
    except Exception as exc:  # noqa: BLE001 — translate to a 404/502
        logger.warning(
            "pr_description.context_fetch_failed",
            repo=payload.repo_full_name,
            pr=payload.pr_number,
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"could not fetch PR context: {exc}",
        ) from exc
    finally:
        gh.close()

    try:
        return await generate_pr_description(ctx)
    except anthropic.APIError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Claude error: {exc}",
        ) from exc
