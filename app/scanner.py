"""
app/scanner.py
─────────────────────────────────────────────────────────────────────────────
Repository scanner — no git clone required.

Enhancements in this version:
  • Parses pyproject.toml [tool.poetry.dependencies] and [project.dependencies].
  • Parses setup.cfg [options] install_requires.
  • Falls back through all known requirements file locations.
  • Normalises package names consistently (hyphens → underscores).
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

RULES_PATH = Path(__file__).parent.parent / "rules" / "deprecations.json"


# ─── Data Models ──────────────────────────────────────────────────────────────

@dataclass
class RepoFile:
    """A Python file discovered in the repository."""
    path: str
    sha: str
    size: int


@dataclass
class ScanResult:
    """A file that contains at least one deprecated pattern."""
    repo_file: RepoFile
    matched_rules: list[dict]
    raw_content: str = ""


# ─── Rules Loader ─────────────────────────────────────────────────────────────

def load_deprecation_rules() -> dict:
    with RULES_PATH.open() as fh:
        return json.load(fh)


def get_active_library_names(rules: dict) -> set[str]:
    return set(rules.get("libraries", {}).keys())


# ─── Package name normaliser ──────────────────────────────────────────────────

def _normalise(name: str) -> str:
    """Lowercase, replace hyphens/dots with underscores."""
    return name.lower().replace("-", "_").replace(".", "_")


# ─── requirements.txt Parser ──────────────────────────────────────────────────

_REQ_PATTERN = re.compile(
    r"^(?P<name>[A-Za-z0-9_\-\.]+)"
    r"(?:[=~!<>]+(?P<version>[^\s;,]+))?",
    re.MULTILINE,
)


def parse_requirements(content: str) -> dict[str, Optional[str]]:
    """Parse requirements.txt into {normalised_name: version_or_None}."""
    packages: dict[str, Optional[str]] = {}
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        m = _REQ_PATTERN.match(line)
        if m:
            packages[_normalise(m.group("name"))] = m.group("version")
    return packages


# ─── pyproject.toml Parser ────────────────────────────────────────────────────

def parse_pyproject_toml(content: str) -> dict[str, Optional[str]]:
    """
    Extract dependencies from pyproject.toml without installing tomllib/tomli.
    Supports both PEP-621 [project.dependencies] and Poetry
    [tool.poetry.dependencies] formats using simple regex scanning.
    """
    packages: dict[str, Optional[str]] = {}

    # PEP-621: dependencies = ["openai>=1.0", "langchain"]
    pep621_block = re.search(
        r'\[project\].*?dependencies\s*=\s*\[(.*?)\]',
        content, re.DOTALL,
    )
    if pep621_block:
        for m in _REQ_PATTERN.finditer(pep621_block.group(1)):
            packages[_normalise(m.group("name"))] = m.group("version")

    # Poetry: [tool.poetry.dependencies] openai = "^1.0"
    poetry_block = re.search(
        r'\[tool\.poetry\.dependencies\](.*?)(?=\[|\Z)',
        content, re.DOTALL,
    )
    if poetry_block:
        for line in poetry_block.group(1).splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("["):
                continue
            kv = re.match(r'^([A-Za-z0-9_\-\.]+)\s*=\s*["\'^~>=<]*([\d\.]+)?', line)
            if kv:
                packages[_normalise(kv.group(1))] = kv.group(2)

    return packages


# ─── setup.cfg Parser ─────────────────────────────────────────────────────────

def parse_setup_cfg(content: str) -> dict[str, Optional[str]]:
    """Extract install_requires from setup.cfg."""
    packages: dict[str, Optional[str]] = {}
    in_requires = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.lower() == "install_requires":
            in_requires = True
            continue
        if in_requires:
            if stripped.startswith("[") or (stripped and not stripped.startswith(" ") and not stripped.startswith("\t") and "=" not in line):
                in_requires = False
                continue
            m = _REQ_PATTERN.match(stripped)
            if m:
                packages[_normalise(m.group("name"))] = m.group("version")
    return packages


# ─── Unified Requirements Fetcher ─────────────────────────────────────────────

_REQUIREMENTS_FILES = [
    ("requirements.txt",          parse_requirements),
    ("requirements/base.txt",     parse_requirements),
    ("requirements/prod.txt",     parse_requirements),
    ("requirements/common.txt",   parse_requirements),
    ("pyproject.toml",            parse_pyproject_toml),
    ("setup.cfg",                 parse_setup_cfg),
]


def fetch_requirements(repo: Repository, ref: str = "HEAD") -> dict[str, Optional[str]]:
    """
    Try each known requirements file in order, merge results.
    Returns combined {normalised_name: version} dict.
    """
    all_packages: dict[str, Optional[str]] = {}

    for filename, parser in _REQUIREMENTS_FILES:
        try:
            content_file = repo.get_contents(filename, ref=ref)
            raw = base64.b64decode(content_file.content).decode("utf-8")
            parsed = parser(raw)
            if parsed:
                logger.info("Found %s in repo %s (%d deps)", filename, repo.full_name, len(parsed))
                all_packages.update(parsed)
        except GithubException:
            continue

    if not all_packages:
        logger.warning("No requirements file found in %s", repo.full_name)
    return all_packages


# ─── File Tree Traversal ──────────────────────────────────────────────────────

_SKIP_DIRS = frozenset([
    "test", "tests", "venv", ".venv", "node_modules",
    "docs", "migrations", "fixtures", "build", "dist",
])


def list_python_files(repo: Repository, ref: str = "HEAD") -> list[RepoFile]:
    """Traverse full git tree and return all Python files, skipping noise dirs."""
    try:
        tree = repo.get_git_tree(ref, recursive=True)
    except GithubException as exc:
        logger.error("Failed to fetch git tree for %s: %s", repo.full_name, exc)
        return []

    py_files: list[RepoFile] = []
    for item in tree.tree:
        if item.type != "blob" or not item.path.endswith(".py"):
            continue
        top_dir = item.path.split("/")[0].lower()
        if any(top_dir.startswith(skip) for skip in _SKIP_DIRS):
            continue
        py_files.append(RepoFile(path=item.path, sha=item.sha, size=item.size or 0))

    logger.info("Found %d Python files in %s", len(py_files), repo.full_name)
    return py_files


# ─── File Content Fetcher ─────────────────────────────────────────────────────

def fetch_file_content(repo: Repository, repo_file: RepoFile) -> str:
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
    content_lower = content.lower()
    return any(lib in content_lower for lib in library_names)


# ─── Main Scan Entry Point ────────────────────────────────────────────────────

def scan_repository(repo: Repository, ref: str = "HEAD") -> list[ScanResult]:
    """
    Full scan pipeline:
    1. Load rules.
    2. Parse all requirements files.
    3. Filter to libraries present in this repo.
    4. Traverse file tree.
    5. Pre-filter files by library mention.
    6. String-match rules against file content.
    7. Return ScanResult list for AST analysis.
    """
    rules = load_deprecation_rules()
    library_names = get_active_library_names(rules)

    installed = fetch_requirements(repo, ref=ref)
    relevant_libs = {
        lib for lib in library_names
        if _normalise(lib) in installed or lib in installed
    }
    if not relevant_libs:
        logger.info("No watched libraries in requirements for %s", repo.full_name)
        return []

    logger.info("Watched libraries detected: %s", relevant_libs)

    py_files = list_python_files(repo, ref=ref)
    if not py_files:
        return []

    results: list[ScanResult] = []

    for repo_file in py_files:
        if repo_file.size > 500_000:
            logger.debug("Skipping large file %s (%d bytes)", repo_file.path, repo_file.size)
            continue

        content = fetch_file_content(repo, repo_file)
        if not content:
            continue

        if not file_mentions_library(content, relevant_libs):
            continue

        matched_rules: list[dict] = []
        for lib in relevant_libs:
            lib_data = rules["libraries"].get(lib, {})
            migration_guide = lib_data.get("migration_guide", "")
            for rule in lib_data.get("rules", []):
                deprecated_call = rule.get("deprecated_call", "")
                if deprecated_call and deprecated_call in content:
                    matched_rules.append({
                        **rule,
                        "_library": lib,
                        "migration_guide": migration_guide,
                    })

        if matched_rules:
            results.append(ScanResult(
                repo_file=repo_file,
                matched_rules=matched_rules,
                raw_content=content,
            ))
            logger.info("Flagged %s — %d rule(s) matched", repo_file.path, len(matched_rules))

    logger.info("Scan complete for %s: %d file(s) need patching", repo.full_name, len(results))
    return results
