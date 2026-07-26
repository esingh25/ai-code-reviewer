"""Multi-pass Claude reviewer.

Runs three independent passes (security, architecture, quality) over each
prompt chunk in parallel via ``asyncio.gather``, then merges their
:class:`ReviewResult` objects into one verdict for the PR.

Design decisions captured in code:

* **Parallel, not sequential.** Each pass is an independent specialization;
  the architecture pass doesn't need the security pass's findings to do its
  job. ``asyncio.gather`` gives us 3 round-trip latency, not 3x.
* **Structured outputs over prompt-only JSON.** ``output_config.format``
  hands Claude a JSON schema and the API enforces it. We don't need a
  markdown-fence-stripping fallback.
* **Per-file chunking for oversized diffs.** Handled in
  :mod:`app.ai.context_builder`; here we just iterate the payloads and
  merge their per-chunk reviews.
* **``model_version`` recorded on every result** so we can reproduce a
  review or attribute a regression to a specific Claude release — see the
  ``model_version`` column in :mod:`app.db.models`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable

import anthropic
from anthropic import AsyncAnthropic

from app.ai.context_builder import PromptPayload, build_prompt_payloads
from app.ai.prompts import (
    ARCHITECTURE_SYSTEM_PROMPT,
    QUALITY_SYSTEM_PROMPT,
    SECURITY_SYSTEM_PROMPT,
    review_response_schema,
)
from app.config import get_settings
from app.github_client.client import PRContext
from app.models.schemas import Category, ReviewComment, ReviewResult, Severity

logger = logging.getLogger(__name__)

# Severity ranking used to merge across passes / chunks. The top-level PR
# verdict takes the worst severity found across all comments.
_SEVERITY_RANK: dict[Severity, int] = {"pass": 0, "minor": 1, "major": 2, "critical": 3}


# --------------------------------------------------------------------------- #
# Pass definitions
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Pass:
    name: Category
    system_prompt: str
    # Effort balances quality vs cost. Security is highest-stakes, so it gets
    # ``high``; the others use ``medium`` to keep per-PR cost predictable.
    effort: str


_PASSES: tuple[_Pass, ...] = (
    _Pass("security", SECURITY_SYSTEM_PROMPT, effort="high"),
    _Pass("architecture", ARCHITECTURE_SYSTEM_PROMPT, effort="medium"),
    _Pass("quality", QUALITY_SYSTEM_PROMPT, effort="medium"),
)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


async def review_pr(ctx: PRContext) -> ReviewResult:
    """Run the full multi-pass review pipeline over a PR.

    Returns a single merged :class:`ReviewResult`. Never raises on a single
    pass failing — that pass contributes nothing to the merged result and is
    logged. We only propagate if EVERY pass failed.
    """

    settings = get_settings()
    client = AsyncAnthropic(api_key=settings.anthropic_api_key)
    payloads = build_prompt_payloads(ctx)
    model = settings.claude_model

    try:
        all_per_pass: list[ReviewResult] = []
        for payload in payloads:
            # Three passes in parallel for this chunk.
            chunk_results = await asyncio.gather(
                *(_run_pass(client, model, p, payload) for p in _PASSES),
                return_exceptions=True,
            )
            for r in chunk_results:
                if isinstance(r, Exception):
                    logger.warning("pass failed: %s", r)
                    continue
                all_per_pass.append(r)

        if not all_per_pass:
            return ReviewResult(
                summary="Review failed: every Claude pass errored. See logs.",
                severity="pass",
                comments=[],
                model_version=model,
                generated_at=datetime.now(timezone.utc),
            )

        merged = _merge(all_per_pass)
        merged.model_version = model
        merged.generated_at = datetime.now(timezone.utc)
        return merged
    finally:
        await client.close()


# --------------------------------------------------------------------------- #
# Per-pass execution
# --------------------------------------------------------------------------- #


async def _run_pass(
    client: AsyncAnthropic, model: str, pass_def: _Pass, payload: PromptPayload
) -> ReviewResult:
    """Run one Claude pass against one prompt chunk."""

    try:
        response = await client.messages.create(
            model=model,
            max_tokens=16_000,
            system=pass_def.system_prompt,
            messages=[{"role": "user", "content": payload.user_message}],
            thinking={"type": "adaptive"},
            output_config={
                "effort": pass_def.effort,
                "format": {
                    "type": "json_schema",
                    "schema": review_response_schema(pass_def.name),
                },
            },
        )
    except anthropic.APIError as exc:
        logger.warning("%s pass: anthropic error: %s", pass_def.name, exc)
        raise

    if response.stop_reason == "refusal":
        logger.warning(
            "%s pass refused: %s",
            pass_def.name,
            getattr(response.stop_details, "explanation", "no explanation"),
        )
        return _empty_result(f"{pass_def.name} pass refused by the model.")

    payload_text = _first_text_block(response)
    if payload_text is None:
        logger.warning("%s pass returned no text block", pass_def.name)
        return _empty_result(f"{pass_def.name} pass returned no content.")

    return _parse_pass_response(payload_text, pass_def.name)


def _first_text_block(response) -> str | None:
    """Return the first text content block, or None if the response is empty."""

    for block in response.content:
        if block.type == "text":
            return block.text
    return None


def _parse_pass_response(text: str, pass_name: Category) -> ReviewResult:
    """Parse Claude's JSON-mode output into a :class:`ReviewResult`.

    Structured outputs makes ``json.loads`` reliable here, but we still guard
    against an empty / malformed response — better to log and skip the pass
    than crash the whole review.
    """

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("%s pass: JSON parse failed: %s", pass_name, exc)
        return _empty_result(f"{pass_name} pass: response was not valid JSON.")

    try:
        comments = [ReviewComment(**c) for c in data.get("comments", [])]
        return ReviewResult(
            summary=data.get("summary", ""),
            severity=data.get("severity", "pass"),
            comments=comments,
        )
    except (TypeError, ValueError) as exc:
        logger.warning("%s pass: schema validation failed: %s", pass_name, exc)
        return _empty_result(f"{pass_name} pass: response did not match schema.")


def _empty_result(message: str) -> ReviewResult:
    return ReviewResult(summary=message, severity="pass", comments=[])


# --------------------------------------------------------------------------- #
# Merge
# --------------------------------------------------------------------------- #


def _merge(parts: list[ReviewResult]) -> ReviewResult:
    """Combine multiple per-pass results into one verdict.

    * Comments are concatenated and deduped by ``(file, line, category, message)``.
    * Top-level severity is the worst severity actually observed in a comment;
      we don't trust each pass's self-reported severity (each pass only sees
      its own category).
    * The merged summary cherry-picks each pass's most useful sentence.
    """

    all_comments: list[ReviewComment] = []
    seen: set[tuple[str, int, str, str]] = set()
    for part in parts:
        for c in part.comments:
            key = (c.file, c.line, c.category, c.message)
            if key in seen:
                continue
            seen.add(key)
            all_comments.append(c)

    worst: Severity = "pass"
    for c in all_comments:
        if _SEVERITY_RANK[c.severity] > _SEVERITY_RANK[worst]:
            worst = c.severity

    summary = _stitch_summary(parts, worst, len(all_comments))
    return ReviewResult(summary=summary, severity=worst, comments=all_comments)


def _stitch_summary(parts: list[ReviewResult], worst: Severity, n_comments: int) -> str:
    """Build a one-paragraph summary from the per-pass summaries.

    We sort findings by severity descending so the most important things lead.
    """

    headline = {
        "critical": "Blocking issues found.",
        "major": "Significant issues to address before merging.",
        "minor": "A few minor improvements suggested.",
        "pass": "Looks good — nothing material found.",
    }[worst]

    pass_lines = [
        f"- {p.summary.strip()}" for p in parts if p.summary and p.summary.strip()
    ]
    pass_text = "\n".join(pass_lines) if pass_lines else "(no per-pass summary)"

    return (
        f"{headline} {n_comments} comment(s) across security, architecture, and quality "
        f"passes.\n\n{pass_text}"
    )


# --------------------------------------------------------------------------- #
# Test seam
# --------------------------------------------------------------------------- #
#
# ``review_pr_with_caller`` lets tests inject a fake "run one pass" callable
# without monkeypatching the Anthropic client. Production code calls
# :func:`review_pr`; tests call this with a stub.

PassRunner = Callable[[_Pass, PromptPayload], Awaitable[ReviewResult]]


async def review_pr_with_caller(ctx: PRContext, runner: PassRunner) -> ReviewResult:
    payloads = build_prompt_payloads(ctx)
    all_per_pass: list[ReviewResult] = []
    for payload in payloads:
        chunk_results = await asyncio.gather(
            *(runner(p, payload) for p in _PASSES),
            return_exceptions=True,
        )
        for r in chunk_results:
            if isinstance(r, Exception):
                logger.warning("pass failed: %s", r)
                continue
            all_per_pass.append(r)
    if not all_per_pass:
        return ReviewResult(
            summary="Review failed: every Claude pass errored.",
            severity="pass",
            comments=[],
        )
    return _merge(all_per_pass)
