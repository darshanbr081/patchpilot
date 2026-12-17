"""
app/scanner.py
─────────────────────────────────────────────────────────────────────────────
Repository scanner — no git clone required.

Responsibilities:
  1. Read `requirements.txt` from the repo via GitHub Contents API.
  2. Parse installed package versions and compare against known deprecated
     versions in rules/deprecations.json.
  3. Traverse the entire repo file tree (via git tree API) and collect all
     Python (.py) file paths.
  4. Return a list of ScanResult objects indicating which files need patching.

All operations use authenticated GitHub REST API calls only — stateless and
disk-free.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from github import Github, GithubException
from github.Repository import Repository

logger = logging.getLogger(__name__)

# Path to the bundled deprecation rules
RULES_PATH = Path(__file__).parent.parent / "rules" / "deprecations.json"


# ─── Data Models ──────────────────────────────────────────────────────────────

@dataclass
class RepoFile:
    """A Python file discovered in the repository."""
    path: str           # e.g. "src/app/client.py"
    sha: str            # blob SHA (used to fetch raw content)
    size: int           # bytes


@dataclass
class ScanResult:
    """A file that contains at least one deprecated pattern."""
    repo_file: RepoFile
    matched_rules: list[dict]   # rules from deprecations.json that matched
    raw_content: str = ""       # populated after fetch_file_content()


# ─── Rules Loader ─────────────────────────────────────────────────────────────

def load_deprecation_rules() -> dict:
    """Load and return the full deprecations.json ruleset."""
    with RULES_PATH.open() as fh:
        return json.load(fh)


def get_active_library_names(rules: dict) -> set[str]:
    """Return the set of library names we care about (e.g. {'openai', 'langchain'})."""
    return set(rules.get("libraries", {}).keys())


# ─── requirements.txt Parser ──────────────────────────────────────────────────

_REQ_PATTERN = re.compile(
    r"^(?P<name>[A-Za-z0-9_\-\.]+)"   # package name
    r"(?:[=~!<>]+(?P<version>[^\s;]+))?",  # optional version specifier
    re.MULTILINE,
)


def parse_requirements(content: str) -> dict[str, Optional[str]]:
    """
    Parse a requirements.txt string into {package_name: version_or_None}.

    Handles common formats:
      openai==0.28.0
      langchain>=0.1,<0.2
      pydantic          (no pin)
      -r other.txt      (skipped)
    """
    packages: dict[str, Optional[str]] = {}
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        m = _REQ_PATTERN.match(line)
        if m:
            name = m.group("name").lower().replace("-", "_").replace(".", "_")
            packages[name] = m.group("version")
    return packages


def fetch_requirements(repo: Repository, ref: str = "HEAD") -> dict[str, Optional[str]]:
    """
    Fetch and parse requirements.txt from the repository root.
    Returns an empty dict if the file doesn't exist.
    """
    for filename in ("requirements.txt", "requirements/base.txt", "requirements/prod.txt"):
        try:
            content_file = repo.get_contents(filename, ref=ref)
            raw = base64.b64decode(content_file.content).decode("utf-8")
            logger.info("Found %s in repo %s", filename, repo.full_name)
            return parse_requirements(raw)
        except GithubException:
            continue
    logger.warning("No requirements.txt found in %s", repo.full_name)
    return {}


# ─── File Tree Traversal ──────────────────────────────────────────────────────

def list_python_files(repo: Repository, ref: str = "HEAD") -> list[RepoFile]:
    """
    Traverse the full git tree recursively via GitHub API and return all
    Python files (.py), skipping test directories and virtual environments.
    """
    SKIP_PREFIXES = ("test", "tests", "venv", ".venv", "node_modules", "docs", "migrations")

    try:
        tree = repo.get_git_tree(ref, recursive=True)
    except GithubException as exc:
        logger.error("Failed to fetch git tree for %s: %s", repo.full_name, exc)
        return []

    py_files: list[RepoFile] = []
    for item in tree.tree:
        if item.type != "blob":
            continue
        if not item.path.endswith(".py"):
            continue
        parts = item.path.split("/")
        if any(parts[0].lower().startswith(skip) for skip in SKIP_PREFIXES):
            continue
        py_files.append(RepoFile(path=item.path, sha=item.sha, size=item.size or 0))

    logger.info("Found %d Python files in %s", len(py_files), repo.full_name)
    return py_files


# ─── File Content Fetcher ─────────────────────────────────────────────────────

def fetch_file_content(repo: Repository, repo_file: RepoFile) -> str:
    """
    Fetch the raw text content of a single file via GitHub blob API.
    Returns empty string on failure.
    """
    try:
        blob = repo.get_git_blob(repo_file.sha)
        if blob.encoding == "base64":
            return base64.b64decode(blob.content).decode("utf-8", errors="replace")
        return blob.content
    except GithubException as exc:
        logger.warning("Could not fetch %s: %s", repo_file.path, exc)
        return ""


# ─── Quick Pre-Filter ─────────────────────────────────────────────────────────

def file_mentions_library(content: str, library_names: set[str]) -> bool:
    """
    Fast string-level pre-filter: does the file even import one of our
    watched libraries? Avoids running the AST extractor on irrelevant files.
    """
    content_lower = content.lower()
    return any(lib in content_lower for lib in library_names)


# ─── Main Scan Entry Point ────────────────────────────────────────────────────

def scan_repository(repo: Repository, ref: str = "HEAD") -> list[ScanResult]:
    """
    Full scan pipeline for a single repository.

    1. Load rules & active library names.
    2. Parse requirements.txt to confirm deprecated packages are present.
    3. List all Python files.
    4. Fetch each file's content and pre-filter by library mention.
    5. Return ScanResult list (content populated) for downstream AST analysis.
    """
    rules = load_deprecation_rules()
    library_names = get_active_library_names(rules)

    # Step 1: check if any watched libraries are actually installed
    installed = fetch_requirements(repo, ref=ref)
    relevant_libs = {
        lib for lib in library_names
        if lib.replace("-", "_") in installed or lib in installed
    }
    if not relevant_libs:
        logger.info("No watched libraries found in requirements.txt for %s", repo.full_name)
        return []

    logger.info("Watched libraries detected: %s", relevant_libs)

    # Step 2: traverse file tree
    py_files = list_python_files(repo, ref=ref)
    if not py_files:
        return []

    results: list[ScanResult] = []

    for repo_file in py_files:
        # Skip very large files (> 500 KB) to stay within free-tier limits
        if repo_file.size > 500_000:
            logger.debug("Skipping large file: %s (%d bytes)", repo_file.path, repo_file.size)
            continue

        content = fetch_file_content(repo, repo_file)
        if not content:
            continue

        # Quick pre-filter — skip files that don't mention any watched lib
        if not file_mentions_library(content, relevant_libs):
            continue

        # Collect all rules that could apply to this file
        matched_rules: list[dict] = []
        for lib in relevant_libs:
            lib_rules = rules["libraries"].get(lib, {}).get("rules", [])
            for rule in lib_rules:
                deprecated_call = rule.get("deprecated_call", "")
                if deprecated_call and deprecated_call in content:
                    matched_rules.append({**rule, "_library": lib})

        if matched_rules:
            scan_result = ScanResult(
                repo_file=repo_file,
                matched_rules=matched_rules,
                raw_content=content,
            )
            results.append(scan_result)
            logger.info(
                "Flagged %s — %d rule(s) matched", repo_file.path, len(matched_rules)
            )

    logger.info(
        "Scan complete for %s: %d file(s) need patching", repo.full_name, len(results)
    )
    return results
