"""Generate a suggested PR description from a diff.

Single-pass Claude call (the multi-pass design only makes sense for *review*,
where each pass has a specialised lens). We reuse the diff renderer from the
context builder so authors get a description grounded in the actual changes,
not just whatever Claude infers from the title.
"""

from __future__ import annotations

import json
from typing import Final

import anthropic
from anthropic import AsyncAnthropic

from app.ai.context_builder import build_prompt_payloads
from app.config import get_settings
from app.github_client.client import PRContext
from app.models.schemas import PRDescription
from app.observability.logging import get_logger

logger = get_logger(__name__)

# JSON schema for structured outputs — mirrors :class:`PRDescription`.
_DESCRIPTION_SCHEMA: Final[dict] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "summary", "changes", "testing_notes"],
    "properties": {
        "title": {
            "type": "string",
            "description": "Under 70 characters. Imperative mood ('Add', 'Fix', 'Refactor'), no trailing period.",
        },
        "summary": {
            "type": "string",
            "description": "2-4 sentences. Lead with WHAT and WHY. Don't describe HOW unless it's surprising.",
        },
        "changes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Bullet list of concrete file-level changes the diff makes.",
        },
        "testing_notes": {
            "type": "string",
            "description": "What the reviewer should test or how the author verified the change. May be empty.",
        },
    },
}


_SYSTEM_PROMPT: Final = """\
You are a senior software engineer helping a coworker write a clear pull \
request description for code they just wrote. Your audience is the human \
reviewer — they need to understand what changed and why, fast.

Rules:
1. Title is under 70 characters, imperative mood ("Add ...", "Fix ...", \
"Refactor ..."), no trailing period.
2. Summary: 2-4 sentences. Lead with WHAT this PR does and WHY it's needed. \
Only describe HOW if it's non-obvious or controversial.
3. Changes: concrete bulleted list. One bullet per meaningful change, \
referencing files when it helps. Skip mechanical refactors and tiny edits.
4. Testing notes: how the change can be verified. Mention added tests when \
present, or "no automated tests added" if not. Keep it honest.
5. Return ONLY a JSON object matching the schema. No prose, no markdown.

If the diff is purely formatting / lint / generated, say so plainly in the \
summary rather than padding the bullet list.
"""


async def generate_pr_description(ctx: PRContext) -> PRDescription:
    """Produce a structured PR description for the given diff."""

    settings = get_settings()
    client = AsyncAnthropic(api_key=settings.anthropic_api_key)
    # Single payload — for an oversized PR we just send the first chunk and
    # let Claude note the truncation in the summary.
    payloads = build_prompt_payloads(ctx)
    payload = payloads[0]

    try:
        response = await client.messages.create(
            model=settings.claude_model,
            max_tokens=4_000,
            system=_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": payload.user_message}],
            thinking={"type": "adaptive"},
            output_config={
                "effort": "medium",
                "format": {"type": "json_schema", "schema": _DESCRIPTION_SCHEMA},
            },
        )
    except anthropic.APIError as exc:
        logger.warning("pr_description.api_error", error=str(exc))
        raise
    finally:
        await client.close()

    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        logger.warning("pr_description.empty_response")
        return PRDescription(
            title=ctx.title or "(no title)",
            summary="Description generation produced no content.",
            changes=[],
            testing_notes="",
        )

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("pr_description.json_parse_failed", error=str(exc))
        return PRDescription(
            title=ctx.title or "(no title)",
            summary="Description generation returned invalid JSON.",
            changes=[],
            testing_notes="",
        )

    return PRDescription(**data)
