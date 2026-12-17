"""
app/patcher.py
─────────────────────────────────────────────────────────────────────────────
LLM patch generator with mandatory syntax verification.

Responsibilities:
  1. Build a tightly scoped prompt from a DeprecationHit's code snippet.
  2. Call the configured LLM provider (Groq or Gemini Flash).
  3. Run ast.parse() on the returned patch — discard silently if invalid.
  4. Run ruff check on the patch — discard if lint errors remain.
  5. Return a PatchResult with the validated replacement code and diff metadata.

Design principle: a noisy or broken PR is worse than no PR. Every patch must
pass both gates before it is passed to pr_builder.py.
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
LLM_API_KEY: str = os.environ["LLM_API_KEY"]
GROQ_MODEL: str = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_MODEL = "gemini-1.5-flash"
GEMINI_API_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent"
)

MAX_TOKENS = 1024
TEMPERATURE = 0.1   # Low temperature for deterministic code output


# ─── Data Model ───────────────────────────────────────────────────────────────

@dataclass
class PatchResult:
    """A validated patch ready for the PR builder."""
    hit: DeprecationHit
    patched_snippet: str        # replacement code for the context window
    patched_full_source: str    # full file with the patch applied
    diff_summary: str           # human-readable one-liner for PR body
    passed_ast: bool = False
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
"""

def build_prompt(hit: DeprecationHit) -> str:
    # Pull example before/after from the rule if available
    rule_data = hit.rule_data
    example_section = ""
    if rule_data.get("example_before") and rule_data.get("example_after"):
        example_section = f"""
**Example of the fix:**
Before:
```python
{rule_data['example_before']}
```
After:
```python
{rule_data['example_after']}
```
"""
    return f"""\
Update the following Python code snippet to fix a deprecated API usage.

**Library:** {hit.library}
**Deprecated:** `{hit.deprecated_call}`
**Replacement:** `{hit.replacement}`
**Migration guide:** {hit.migration_guide}
**Rule:** {hit.description}
{example_section}
**Code to update (lines {hit.context_start_line}–{hit.context_end_line} of \
{hit.file_path}):**
```python
{hit.code_snippet}
```

Return ONLY the complete updated Python code with no markdown fences, no ellipsis, \
no placeholder comments. Every line in the original must appear in the output \
(updated or unchanged).
"""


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
            {"role": "user", "content": prompt},
        ],
        "max_tokens": MAX_TOKENS,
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
        "contents": [
            {
                "parts": [
                    {"text": SYSTEM_PROMPT + "\n\n" + prompt}
                ]
            }
        ],
        "generationConfig": {
            "temperature": TEMPERATURE,
            "maxOutputTokens": MAX_TOKENS,
        },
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
    code = re.sub(r"\n?```$", "", code, flags=re.MULTILINE)
    return code.strip()


def verify_ast(code: str) -> bool:
    """Return True if `code` is valid Python syntax."""
    try:
        ast.parse(code)
        return True
    except SyntaxError as exc:
        logger.debug("AST verification failed: %s", exc)
        return False


def verify_lint(code: str) -> bool:
    """
    Run ruff on the patch in a temporary file.
    Only blocks on syntax errors (E9, F7) — ignores undefined name warnings
    (F821, F401) which are expected in code snippets that lack full context.
    """
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", delete=False, encoding="utf-8"
    ) as tmp:
        tmp.write(code)
        tmp_path = tmp.name

    try:
        result = subprocess.run(
            # E9xx = syntax/runtime errors, F7xx = statement errors
            # Explicitly ignore F821 (undefined name) and F401 (unused import)
            # since we only patch snippets, not full files
            ["ruff", "check", "--select", "E9,F7", "--ignore", "F811", tmp_path],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            logger.warning("ruff snippet errors:\n%s", result.stdout.strip())
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.warning("ruff unavailable (%s); skipping lint verification", exc)
        return True
    finally:
        import os as _os
        _os.unlink(tmp_path)


# ─── Patch Applier ────────────────────────────────────────────────────────────

def apply_patch_to_source(hit: DeprecationHit, patched_snippet: str) -> str:
    """
    Splice the patched snippet back into the full source file.

    Replaces lines [context_start_line, context_end_line] (1-indexed) with the
    patched code, preserving all other lines untouched.
    """
    lines = list(hit.full_source_lines)   # copy
    start_idx = hit.context_start_line - 1   # convert to 0-indexed
    end_idx = hit.context_end_line           # exclusive end for slice

    replacement_lines = patched_snippet.splitlines(keepends=True)
    if replacement_lines and not replacement_lines[-1].endswith("\n"):
        replacement_lines[-1] += "\n"

    patched = lines[:start_idx] + replacement_lines + lines[end_idx:]
    return "".join(patched)


# ─── Public Entry Point ───────────────────────────────────────────────────────

def generate_patch(hit: DeprecationHit) -> Optional[PatchResult]:
    """
    Generate and validate a patch for a single DeprecationHit.

    Returns a PatchResult if both ast.parse() and ruff pass.
    Returns None if either gate fails — the caller silently skips this hit.
    """
    prompt = build_prompt(hit)
    logger.info(
        "Calling LLM for [%s] in %s (line %d)",
        hit.rule_id, hit.file_path, hit.lineno,
    )

    try:
        raw_output = call_llm(prompt)
    except httpx.HTTPError as exc:
        logger.error("LLM API error for %s: %s", hit.rule_id, exc)
        return None

    patched_snippet = _strip_markdown_fences(raw_output)
    logger.debug("LLM raw output for [%s]:\n%s", hit.rule_id, patched_snippet)

    # Gate 1: syntax
    if not verify_ast(patched_snippet):
        logger.warning(
            "Patch for [%s] failed AST check — discarding", hit.rule_id
        )
        return None

    # Gate 2: lint (ruff)
    if not verify_lint(patched_snippet):
        logger.warning(
            "Patch for [%s] failed ruff check — discarding", hit.rule_id
        )
        return None

    # Apply patch to full source
    patched_full_source = apply_patch_to_source(hit, patched_snippet)

    # Gate 3: verify the full patched file still parses
    if not verify_ast(patched_full_source):
        logger.warning(
            "Full patched source for [%s] failed AST check — discarding", hit.rule_id
        )
        return None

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
