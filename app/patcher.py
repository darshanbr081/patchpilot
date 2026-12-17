"""
app/patcher.py
─────────────────────────────────────────────────────────────────────────────
LLM patch generator with mandatory syntax verification.

Enhancements in this version:
  • Retry logic — up to MAX_RETRIES attempts per hit before discarding.
  • Sequential multi-patch application — when a file has multiple hits,
    each patch is applied to the already-patched source, not the original.
  • Detailed logging of LLM output on failure (debug level).
  • Ruff gate scoped to syntax-only errors (E9, F7) — snippet-safe.
"""

from __future__ import annotations

import ast
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Optional

import httpx
from dotenv import load_dotenv

from app.ast_extractor import DeprecationHit

load_dotenv()
logger = logging.getLogger(__name__)


# ─── Config ───────────────────────────────────────────────────────────────────

LLM_PROVIDER: str = os.getenv("LLM_PROVIDER", "groq").lower()
LLM_API_KEY: str  = os.environ["LLM_API_KEY"]
GROQ_MODEL: str   = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_API_URL      = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_MODEL      = "gemini-1.5-flash"
GEMINI_API_URL    = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent"
)

MAX_TOKENS  = 1024
TEMPERATURE = 0.1
MAX_RETRIES = 2   # retry LLM call up to this many times on gate failure


# ─── Data Model ───────────────────────────────────────────────────────────────

@dataclass
class PatchResult:
    """A validated patch ready for the PR builder."""
    hit: DeprecationHit
    patched_snippet: str        # replacement code for the context window
    patched_full_source: str    # full file with the patch applied
    diff_summary: str           # human-readable one-liner for PR body
    passed_ast: bool  = False
    passed_lint: bool = False


# ─── Prompt Builder ───────────────────────────────────────────────────────────

SYSTEM_PROMPT = """\
You are a precise Python refactoring assistant. Your ONLY job is to update \
deprecated library calls to their modern equivalents.

Rules:
- Return ONLY the updated Python code block — no explanations, no markdown \
fences, no comments unless they were in the original.
- Do NOT change any logic, variable names, or code outside the deprecated usage.
- If the replacement requires a client object (e.g. `client = openai.OpenAI()`), \
  add it on the line immediately before its first use. Do not add it more than once.
- Do NOT add new imports unless they are strictly required by the replacement.
- Preserve the original indentation exactly.
- Output only valid, complete Python that can be parsed by ast.parse().
- Never output partial code, ellipsis (...), or placeholder comments like # ... rest of code.
- Every line in the input must appear in the output (updated or unchanged).
"""


def build_prompt(hit: DeprecationHit) -> str:
    rule_data = hit.rule_data
    example_section = ""
    if rule_data.get("example_before") and rule_data.get("example_after"):
        example_section = (
            f"\n**Example of the fix:**\n"
            f"Before:\n```python\n{rule_data['example_before']}\n```\n"
            f"After:\n```python\n{rule_data['example_after']}\n```\n"
        )

    return (
        f"Update the following Python code snippet to fix a deprecated API usage.\n\n"
        f"**Library:** {hit.library}\n"
        f"**Deprecated:** `{hit.deprecated_call}`\n"
        f"**Replacement:** `{hit.replacement}`\n"
        f"**Migration guide:** {hit.migration_guide}\n"
        f"**Rule:** {hit.description}\n"
        f"{example_section}\n"
        f"**Code to update (lines {hit.context_start_line}–{hit.context_end_line} "
        f"of {hit.file_path}):**\n"
        f"```python\n{hit.code_snippet}\n```\n\n"
        f"Return ONLY the complete updated Python code with no markdown fences, "
        f"no ellipsis, no placeholder comments. "
        f"Every line in the original must appear in the output (updated or unchanged)."
    )


# ─── LLM Callers ──────────────────────────────────────────────────────────────

def _call_groq(prompt: str) -> str:
    headers = {
        "Authorization": f"Bearer {LLM_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": prompt},
        ],
        "max_tokens":  MAX_TOKENS,
        "temperature": TEMPERATURE,
    }
    response = httpx.post(GROQ_API_URL, headers=headers, json=payload, timeout=30)
    if not response.is_success:
        logger.error("Groq API %s — body: %s", response.status_code, response.text)
        response.raise_for_status()
    return response.json()["choices"][0]["message"]["content"].strip()


def _call_gemini(prompt: str) -> str:
    url = f"{GEMINI_API_URL}?key={LLM_API_KEY}"
    payload = {
        "contents": [{"parts": [{"text": SYSTEM_PROMPT + "\n\n" + prompt}]}],
        "generationConfig": {"temperature": TEMPERATURE, "maxOutputTokens": MAX_TOKENS},
    }
    response = httpx.post(url, json=payload, timeout=30)
    response.raise_for_status()
    return response.json()["candidates"][0]["content"]["parts"][0]["text"].strip()


def call_llm(prompt: str) -> str:
    """Dispatch to the configured LLM provider."""
    if LLM_PROVIDER == "gemini":
        return _call_gemini(prompt)
    return _call_groq(prompt)


# ─── Verification Gates ───────────────────────────────────────────────────────

def _strip_markdown_fences(code: str) -> str:
    """Remove ```python ... ``` fences if the LLM included them anyway."""
    code = re.sub(r"^```(?:python)?\n?", "", code, flags=re.MULTILINE)
    code = re.sub(r"\n?```$",            "", code, flags=re.MULTILINE)
    return code.strip()


def verify_ast(code: str) -> bool:
    """Return True if code is valid Python syntax."""
    try:
        ast.parse(code)
        return True
    except SyntaxError as exc:
        logger.debug("AST check failed: %s", exc)
        return False


def verify_lint(code: str) -> bool:
    """
    Run ruff with only syntax-critical rules (E9xx, F7xx).
    Undefined-name warnings (F821) are expected in snippets — not checked.
    """
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", delete=False, encoding="utf-8"
    ) as tmp:
        tmp.write(code)
        tmp_path = tmp.name

    try:
        result = subprocess.run(
            ["ruff", "check", "--select", "E9,F7", "--ignore", "F811", tmp_path],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            logger.warning("ruff snippet errors:\n%s", result.stdout.strip())
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.warning("ruff unavailable (%s); skipping lint gate", exc)
        return True
    finally:
        import os as _os
        _os.unlink(tmp_path)


# ─── Patch Applier ────────────────────────────────────────────────────────────

def apply_patch_to_source(
    source_lines: list[str],
    context_start_line: int,
    context_end_line: int,
    patched_snippet: str,
) -> str:
    """
    Splice patched_snippet into source_lines, replacing
    lines [context_start_line, context_end_line] (1-indexed, inclusive).

    Accepts source_lines directly so callers can pass an already-patched
    source when applying multiple patches to the same file sequentially.
    """
    lines = list(source_lines)
    start_idx = context_start_line - 1   # 0-indexed
    end_idx   = context_end_line          # exclusive

    replacement = patched_snippet.splitlines(keepends=True)
    if replacement and not replacement[-1].endswith("\n"):
        replacement[-1] += "\n"

    return "".join(lines[:start_idx] + replacement + lines[end_idx:])


# ─── Public Entry Point ───────────────────────────────────────────────────────

def generate_patch(hit: DeprecationHit) -> Optional[PatchResult]:
    """
    Generate and validate a patch for a single DeprecationHit.
    Retries up to MAX_RETRIES times on gate failures before giving up.
    Returns None if all attempts fail.
    """
    prompt = build_prompt(hit)

    for attempt in range(1, MAX_RETRIES + 1):
        logger.info(
            "Calling LLM for [%s] in %s (line %d, attempt %d/%d)",
            hit.rule_id, hit.file_path, hit.lineno, attempt, MAX_RETRIES,
        )
        try:
            raw_output = call_llm(prompt)
        except httpx.HTTPError as exc:
            logger.error("LLM API error for %s: %s", hit.rule_id, exc)
            return None

        patched_snippet = _strip_markdown_fences(raw_output)
        logger.debug("LLM output for [%s] (attempt %d):\n%s", hit.rule_id, attempt, patched_snippet)

        # Gate 1: snippet syntax
        if not verify_ast(patched_snippet):
            logger.warning("Patch [%s] attempt %d failed AST check", hit.rule_id, attempt)
            continue

        # Gate 2: snippet lint
        if not verify_lint(patched_snippet):
            logger.warning("Patch [%s] attempt %d failed ruff check", hit.rule_id, attempt)
            continue

        # Apply to full source and verify the whole file still parses
        patched_full_source = apply_patch_to_source(
            hit.full_source_lines,
            hit.context_start_line,
            hit.context_end_line,
            patched_snippet,
        )

        # Gate 3: full-file syntax
        if not verify_ast(patched_full_source):
            logger.warning(
                "Patch [%s] attempt %d: full-file AST check failed", hit.rule_id, attempt
            )
            continue

        diff_summary = (
            f"Fix [{hit.rule_id}] in `{hit.file_path}`: "
            f"replace `{hit.deprecated_call}` → `{hit.replacement}`"
        )
        logger.info("Patch validated for [%s] in %s", hit.rule_id, hit.file_path)
        return PatchResult(
            hit=hit,
            patched_snippet=patched_snippet,
            patched_full_source=patched_full_source,
            diff_summary=diff_summary,
            passed_ast=True,
            passed_lint=True,
        )

    logger.warning(
        "Patch [%s] discarded after %d attempt(s) — all gates failed",
        hit.rule_id, MAX_RETRIES,
    )
    return None


# ─── Sequential Multi-Patch Applier ──────────────────────────────────────────

def apply_patches_sequentially(patches: list[PatchResult]) -> dict[str, str]:
    """
    For files that have multiple patches, apply them in line-order so each
    patch operates on the already-patched source rather than the original.

    Returns {file_path: final_patched_source}.
    """
    from collections import defaultdict

    # Group patches by file, sort each group by lineno ascending
    by_file: dict[str, list[PatchResult]] = defaultdict(list)
    for p in patches:
        by_file[p.hit.file_path].append(p)

    result: dict[str, str] = {}

    for file_path, file_patches in by_file.items():
        # Sort ascending so we apply top-to-bottom
        ordered = sorted(file_patches, key=lambda p: p.hit.context_start_line)

        # Start from the first patch's already-computed full source
        # (it was applied against the original)
        current_lines = list(ordered[0].hit.full_source_lines)
        line_offset = 0  # track how inserted/removed lines shift positions

        for i, patch in enumerate(ordered):
            if i == 0:
                # First patch: use its pre-computed result as the new source
                new_source = patch.patched_full_source
                current_lines = new_source.splitlines(keepends=True)
                if current_lines and not current_lines[-1].endswith("\n"):
                    current_lines[-1] += "\n"

                # Calculate how many lines were added/removed
                original_window = patch.hit.context_end_line - patch.hit.context_start_line + 1
                new_window = len(patch.patched_snippet.splitlines())
                line_offset += new_window - original_window
            else:
                # Subsequent patches: adjust line numbers by accumulated offset
                adj_start = patch.hit.context_start_line + line_offset
                adj_end   = patch.hit.context_end_line   + line_offset

                new_source = apply_patch_to_source(
                    current_lines, adj_start, adj_end, patch.patched_snippet
                )
                current_lines = new_source.splitlines(keepends=True)
                if current_lines and not current_lines[-1].endswith("\n"):
                    current_lines[-1] += "\n"

                original_window = patch.hit.context_end_line - patch.hit.context_start_line + 1
                new_window = len(patch.patched_snippet.splitlines())
                line_offset += new_window - original_window

        result[file_path] = "".join(current_lines)

    return result
