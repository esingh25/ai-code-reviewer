"""Assemble the prompt payload Claude sees.

Two responsibilities:

1. **Render** a :class:`PRContext` into a human-readable diff block and the
   surrounding metadata (PR title, body, languages, recent commits) that
   helps Claude reason about *intent*.
2. **Chunk** oversized PRs at file boundaries. Per the design decision in
   the README, we split the diff per-file and let the merge step downstream
   combine the per-file reviews.

The chunking strategy is intentionally simple: estimate token count via a
characters/4 heuristic (close enough for triage), and split once the
running total crosses a configurable budget. Sonnet 4.6's 1M context is
generous so we mostly never split — but the path exists for the
``terraform-rewrites-everything`` PRs that occasionally show up.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath

from app.github_client.client import PRContext
from app.models.schemas import DiffFile, ParsedDiff


# Rough chars-per-token estimate. Real tokenization is ~3.5 for English code;
# we round to 4 to stay conservative. For accurate counts the Anthropic SDK
# offers ``client.messages.count_tokens(...)`` — overkill for a triage check.
_CHARS_PER_TOKEN = 4

# Default per-request budget for the diff portion of the prompt. Leaves
# plenty of headroom under Sonnet 4.6's 1M context after we add system
# prompt + metadata + Claude's own output.
DEFAULT_DIFF_TOKEN_BUDGET = 120_000


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class PromptPayload:
    """One ready-to-send user-message body, plus the chunk it represents."""

    user_message: str
    files_included: list[str]
    is_full_pr: bool  # True when no chunking happened


def build_prompt_payloads(
    ctx: PRContext,
    *,
    diff_token_budget: int = DEFAULT_DIFF_TOKEN_BUDGET,
) -> list[PromptPayload]:
    """Render a :class:`PRContext` into one or more prompt payloads.

    Returns a single payload for normally-sized PRs. For oversized diffs we
    return one payload per chunk; the reviewer runs each chunk through all
    three Claude passes and the caller merges the results.
    """

    diff_chunks = _chunk_diff(ctx.diff, token_budget=diff_token_budget)
    base_meta = _render_metadata(ctx)
    is_full_pr = len(diff_chunks) == 1

    payloads: list[PromptPayload] = []
    for chunk_idx, chunk in enumerate(diff_chunks, start=1):
        diff_text = _render_diff(chunk)
        chunk_header = (
            ""
            if is_full_pr
            else f"\n(Chunk {chunk_idx} of {len(diff_chunks)}; chunked at file boundaries.)\n"
        )
        user_message = base_meta + chunk_header + "\n## Diff\n\n" + diff_text
        payloads.append(
            PromptPayload(
                user_message=user_message,
                files_included=[f.path for f in chunk],
                is_full_pr=is_full_pr,
            )
        )
    return payloads


def detect_languages(diff: ParsedDiff) -> list[str]:
    """Map file extensions to language names — used to give Claude context."""

    seen: set[str] = set()
    for f in diff.files:
        lang = _EXT_TO_LANGUAGE.get(PurePosixPath(f.path).suffix.lower())
        if lang:
            seen.add(lang)
    return sorted(seen)


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def _render_metadata(ctx: PRContext) -> str:
    """Everything before the diff: title, body, languages, recent commits."""

    languages = detect_languages(ctx.diff)
    languages_str = ", ".join(languages) if languages else "(none detected)"

    body = ctx.body.strip() or "(no description provided)"

    if ctx.recent_commit_messages:
        commits = "\n".join(
            f"- {_first_line(msg)}" for msg in ctx.recent_commit_messages
        )
    else:
        commits = "(none)"

    return (
        f"# Pull request\n\n"
        f"Repository: {ctx.repo_full_name}\n"
        f"PR #{ctx.pr_number} — {ctx.title}\n"
        f"Author: @{ctx.author_login or 'unknown'}\n"
        f"Base: {ctx.base_ref}  ←  Head: {ctx.head_ref} ({ctx.head_sha[:7]})\n"
        f"Detected languages: {languages_str}\n\n"
        f"## Author description\n\n{body}\n\n"
        f"## Recent commit messages on this branch\n\n{commits}\n"
    )


def _render_diff(files: list[DiffFile]) -> str:
    """Render a list of files as the per-file blocks Claude sees.

    We surface NEW-side line numbers prominently — Claude's comments need to
    cite those for downstream comment posting to work.
    """

    parts: list[str] = []
    for f in files:
        header = f"### {f.path}  [{f.status}]"
        if f.old_path and f.old_path != f.path:
            header += f"  (renamed from {f.old_path})"
        if f.is_binary:
            parts.append(header + "\n(binary file — skipped)\n")
            continue
        parts.append(header)
        for hunk in f.hunks:
            parts.append(
                f"@@ new lines {hunk.new_start}..{hunk.new_start + hunk.new_length - 1} @@"
                + (f"  {hunk.header}" if hunk.header else "")
            )
            for ln in hunk.lines:
                prefix = {"addition": "+", "deletion": "-", "context": " "}[ln.kind]
                ln_no = ln.new_line_no if ln.new_line_no is not None else "  "
                parts.append(f"{prefix} {ln_no:>5}  {ln.content}")
        parts.append("")  # trailing blank for readability
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# Chunking
# --------------------------------------------------------------------------- #


def _chunk_diff(diff: ParsedDiff, *, token_budget: int) -> list[list[DiffFile]]:
    """Split files into chunks that fit within ``token_budget`` rough tokens.

    Files are kept whole — splitting mid-file would force the merge step to
    deduplicate line-number comments, which isn't worth the complexity. A
    single oversized file goes into its own chunk regardless of budget; the
    review may be lower-quality but at least the file is seen.
    """

    chunks: list[list[DiffFile]] = []
    current: list[DiffFile] = []
    current_tokens = 0

    for f in diff.files:
        tokens = _estimate_file_tokens(f)
        if current and current_tokens + tokens > token_budget:
            chunks.append(current)
            current, current_tokens = [], 0
        current.append(f)
        current_tokens += tokens

    if current:
        chunks.append(current)
    if not chunks:
        chunks = [[]]  # always return at least one (empty) chunk
    return chunks


def _estimate_file_tokens(f: DiffFile) -> int:
    if f.is_binary:
        return 50  # the header alone
    chars = sum(len(ln.content) + 8 for hunk in f.hunks for ln in hunk.lines)
    return max(chars // _CHARS_PER_TOKEN, 50)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _first_line(text: str) -> str:
    return text.splitlines()[0] if text else ""


_EXT_TO_LANGUAGE: dict[str, str] = {
    ".py": "Python",
    ".pyi": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
    ".rb": "Ruby",
    ".php": "PHP",
    ".cs": "C#",
    ".cpp": "C++",
    ".cc": "C++",
    ".c": "C",
    ".h": "C/C++ header",
    ".hpp": "C++ header",
    ".swift": "Swift",
    ".m": "Objective-C",
    ".sh": "Shell",
    ".bash": "Shell",
    ".sql": "SQL",
    ".yml": "YAML",
    ".yaml": "YAML",
    ".tf": "Terraform",
    ".dockerfile": "Dockerfile",
    ".md": "Markdown",
    ".html": "HTML",
    ".css": "CSS",
    ".scss": "SCSS",
}


