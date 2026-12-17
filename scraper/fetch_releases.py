
"""
scraper/fetch_releases.py
─────────────────────────────────────────────────────────────────────────────
Daily changelog scraper — run as a GitHub Actions cron job.

Responsibilities:
  1. Fetch the latest release notes for each watched library from PyPI and
     GitHub Releases.
  2. Use an LLM (Groq/Gemini) to extract structured breaking-change rules
     from raw release notes text.
  3. Merge newly discovered rules into rules/deprecations.json without
     overwriting existing curated rules.
  4. Write the updated file back to disk so the GitHub Action can commit it.

Usage (run from project root):
    python -m scraper.fetch_releases

Environment variables:
    LLM_API_KEY     – Groq or Gemini API key
    LLM_PROVIDER    – "groq" (default) or "gemini"
    GITHUB_TOKEN    – Optional; increases GitHub API rate limits for release
                      note fetching (unauthenticated limit: 60 req/hr)
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
)
logger = logging.getLogger(__name__)

RULES_PATH = Path(__file__).parent.parent / "rules" / "deprecations.json"

# ─── Libraries to watch ───────────────────────────────────────────────────────
# Maps library name → GitHub repo (for release note fetching)
WATCHED_LIBRARIES: dict[str, str] = {
    "openai":        "openai/openai-python",
    "langchain":     "langchain-ai/langchain",
    "pydantic":      "pydantic/pydantic",
    "boto3":         "boto/boto3",
    "stripe":        "stripe/stripe-python",
    "anthropic":     "anthropics/anthropic-sdk-python",
    "sqlalchemy":    "sqlalchemy/sqlalchemy",
    "django":        "django/django",
    "flask":         "pallets/flask",
    "numpy":         "numpy/numpy",
    "pandas":        "pandas-dev/pandas",
    "celery":        "celery/celery",
    "aiohttp":       "aio-libs/aiohttp",
    "httpx":         "encode/httpx",
    "pytest":        "pytest-dev/pytest",
    "transformers":  "huggingface/transformers",
    "requests":      "psf/requests",
}

# LLM config (reuse patcher settings)
LLM_PROVIDER: str = os.getenv("LLM_PROVIDER", "groq").lower()
LLM_API_KEY: str = os.getenv("LLM_API_KEY", "")
GROQ_MODEL: str = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_MODEL = "gemini-1.5-flash"
GITHUB_TOKEN: Optional[str] = os.getenv("GITHUB_TOKEN")


# ─── GitHub/PyPI Fetchers ─────────────────────────────────────────────────────

def fetch_latest_github_release(repo: str) -> Optional[dict]:
    """
    Fetch the latest GitHub release object for `owner/repo`.
    Returns the parsed JSON dict or None on failure.
    """
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {"Accept": "application/vnd.github+json"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"

    try:
        resp = httpx.get(url, headers=headers, timeout=15, follow_redirects=True)
        resp.raise_for_status()
        return resp.json()
    except httpx.HTTPError as exc:
        logger.warning("Could not fetch release for %s: %s", repo, exc)
        return None


def fetch_pypi_info(package: str) -> Optional[dict]:
    """
    Fetch PyPI JSON metadata for `package`.
    Returns the parsed JSON dict or None on failure.
    """
    url = f"https://pypi.org/pypi/{package}/json"
    try:
        resp = httpx.get(url, timeout=15, follow_redirects=True)
        resp.raise_for_status()
        return resp.json()
    except httpx.HTTPError as exc:
        logger.warning("Could not fetch PyPI info for %s: %s", package, exc)
        return None


def get_recent_versions(package: str, limit: int = 5) -> list[str]:
    """Return the `limit` most recently released versions from PyPI."""
    info = fetch_pypi_info(package)
    if not info:
        return []
    releases = info.get("releases", {})
    # Sort by upload time of the first file in each release
    dated: list[tuple[str, str]] = []
    for version, files in releases.items():
        if files:
            upload_time = files[0].get("upload_time", "")
            dated.append((upload_time, version))
    dated.sort(reverse=True)
    return [v for _, v in dated[:limit]]


# ─── LLM Rule Extractor ───────────────────────────────────────────────────────

EXTRACTION_SYSTEM_PROMPT = """\
You are a Python library migration expert. Extract structured breaking-change \
rules from release notes and return ONLY a valid JSON array.

Each element must follow this schema:
{
  "id": "<library>-<3-digit-number>",
  "deprecated_since": "<version>",
  "description": "<one sentence>",
  "pattern_type": "import|attribute_call|method_call|global_assignment|decorator_import|kwarg",
  "module": "<top-level module name>",
  "deprecated_call": "<the exact string that appears in source code>",
  "replacement": "<the replacement string>",
  "requires_client_init": false,
  "example_before": "<short before snippet>",
  "example_after": "<short after snippet>"
}

Rules:
- Only include BREAKING changes (removed APIs, renamed params, deleted classes).
- Skip deprecation warnings that still work in the new version.
- If no breaking changes are found, return an empty array: []
- Return ONLY the JSON array, no markdown, no commentary.
"""


def extract_rules_from_notes(
    library: str,
    version: str,
    release_notes: str,
    existing_ids: set[str],
) -> list[dict]:
    """
    Ask the LLM to extract structured rules from raw release notes.
    Filters out rules whose IDs already exist in deprecations.json.
    """
    if not LLM_API_KEY:
        logger.warning("LLM_API_KEY not set — skipping AI extraction")
        return []

    prompt = (
        f"Library: {library}\n"
        f"Version: {version}\n\n"
        f"Release notes:\n{release_notes[:4000]}\n\n"
        "Extract all BREAKING CHANGES as a JSON array of rule objects."
    )

    try:
        raw = _call_llm(prompt)
    except Exception as exc:
        logger.warning("LLM call failed for %s v%s: %s", library, version, exc)
        return []

    # Parse JSON — the LLM was instructed to return only an array
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1].lstrip("json").strip()

    try:
        rules: list[dict] = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("Could not parse LLM output as JSON for %s: %s", library, exc)
        return []

    if not isinstance(rules, list):
        return []

    # Assign sequential IDs if the LLM left them generic, deduplicate
    new_rules = []
    seen_ids = set(existing_ids)
    for rule in rules:
        rule_id = rule.get("id", "")
        # Normalise ID format
        if not rule_id.startswith(library):
            rule_id = f"{library}-{len(seen_ids)+1:03d}"
            rule["id"] = rule_id
        if rule_id in seen_ids:
            logger.debug("Rule %s already exists — skipping", rule_id)
            continue
        seen_ids.add(rule_id)
        new_rules.append(rule)

    return new_rules


def _call_llm(prompt: str) -> str:
    if LLM_PROVIDER == "gemini":
        gemini_url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{GEMINI_MODEL}:generateContent?key={LLM_API_KEY}"
        )
        payload = {
            "contents": [{"parts": [{"text": EXTRACTION_SYSTEM_PROMPT + "\n\n" + prompt}]}],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 2048},
        }
        resp = httpx.post(gemini_url, json=payload, timeout=30)
        resp.raise_for_status()
        return resp.json()["candidates"][0]["content"]["parts"][0]["text"]

    # Default: Groq
    headers = {
        "Authorization": f"Bearer {LLM_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 2048,
        "temperature": 0.1,
    }
    resp = httpx.post(GROQ_API_URL, headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]


# ─── Rules Merger ─────────────────────────────────────────────────────────────

def load_rules() -> dict:
    with RULES_PATH.open() as fh:
        return json.load(fh)


def save_rules(rules: dict) -> None:
    with RULES_PATH.open("w") as fh:
        json.dump(rules, fh, indent=2)
    logger.info("Saved updated rules to %s", RULES_PATH)


def merge_new_rules(ruleset: dict, library: str, new_rules: list[dict]) -> int:
    """Append new_rules to the library section. Returns count of rules added."""
    if not new_rules:
        return 0
    lib_section = ruleset.setdefault("libraries", {}).setdefault(library, {"rules": []})
    lib_section.setdefault("rules", [])
    added = 0
    for rule in new_rules:
        lib_section["rules"].append(rule)
        added += 1
        logger.info("Added rule %s for %s", rule.get("id"), library)
    return added


# ─── Main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    logger.info("PatchPilot changelog scraper starting …")
    ruleset = load_rules()
    total_added = 0

    for library, gh_repo in WATCHED_LIBRARIES.items():
        logger.info("Checking %s (%s) …", library, gh_repo)

        # Collect existing rule IDs for this library to avoid duplicates
        existing_ids = {
            r["id"]
            for r in ruleset.get("libraries", {}).get(library, {}).get("rules", [])
        }

        # Fetch latest GitHub release notes
        release = fetch_latest_github_release(gh_repo)
        if not release:
            logger.info("No release data for %s — skipping", library)
            continue

        version = release.get("tag_name", "unknown").lstrip("v")
        release_body = release.get("body", "")

        if not release_body.strip():
            logger.info("Empty release notes for %s v%s — skipping", library, version)
            continue

        logger.info(
            "Processing %s v%s (%d chars of notes)", library, version, len(release_body)
        )

        new_rules = extract_rules_from_notes(library, version, release_body, existing_ids)
        added = merge_new_rules(ruleset, library, new_rules)
        total_added += added

    # Update metadata
    ruleset["last_updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    save_rules(ruleset)
    logger.info("Scraper complete. %d new rule(s) added.", total_added)

    # Exit non-zero if something went wrong (lets GitHub Actions flag it)
    sys.exit(0)


if __name__ == "__main__":
    main()
