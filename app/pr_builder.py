"""
app/pr_builder.py
─────────────────────────────────────────────────────────────────────────────
GitHub PR creator — creates a branch, commits patch(es), and opens a PR.

Responsibilities:
  1. Group PatchResult objects by file path (one commit per file).
  2. Create a new branch off the repo's default branch via GitHub Contents API.
  3. Commit each patched file (base64-encoded blob update).
  4. Open a Pull Request with a structured, human-readable body.
  5. Add the `patchpilot` label (creates it if missing).

All operations are stateless GitHub REST API calls — no local git required.
"""

from __future__ import annotations

import base64
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from github import Github, GithubException, InputGitAuthor
from github.Repository import Repository

from app.patcher import PatchResult

logger = logging.getLogger(__name__)


# ─── Config ───────────────────────────────────────────────────────────────────

BRANCH_PREFIX = "patchpilot/"
LABEL_NAME = "patchpilot"
LABEL_COLOR = "7B61FF"      # purple
LABEL_DESCRIPTION = "Automated deprecation fix by PatchPilot"
BOT_AUTHOR = InputGitAuthor("PatchPilot Bot", "bot@patchpilot.dev")


# ─── Data Model ───────────────────────────────────────────────────────────────

@dataclass
class PRResult:
    pr_url: str
    branch_name: str
    files_patched: list[str]
    pr_number: int


# ─── Label Helper ─────────────────────────────────────────────────────────────

def ensure_label(repo: Repository) -> None:
    """Create the patchpilot label if it doesn't already exist."""
    try:
        repo.get_label(LABEL_NAME)
    except GithubException:
        try:
            repo.create_label(
                name=LABEL_NAME,
                color=LABEL_COLOR,
                description=LABEL_DESCRIPTION,
            )
            logger.info("Created label '%s' in %s", LABEL_NAME, repo.full_name)
        except GithubException as exc:
            logger.warning("Could not create label: %s", exc)


# ─── Branch Creator ───────────────────────────────────────────────────────────

def create_branch(repo: Repository, branch_name: str, base_ref: str) -> str:
    """
    Create a new branch off `base_ref` SHA.
    Returns the SHA of the base commit.
    """
    base_branch = repo.get_branch(base_ref)
    base_sha = base_branch.commit.sha

    try:
        repo.create_git_ref(
            ref=f"refs/heads/{branch_name}",
            sha=base_sha,
        )
        logger.info("Created branch '%s' at SHA %s", branch_name, base_sha[:8])
    except GithubException as exc:
        # Branch already exists (retry scenario) — reuse it
        if exc.status == 422:
            logger.info("Branch '%s' already exists — reusing", branch_name)
        else:
            raise

    return base_sha


# ─── File Committer ───────────────────────────────────────────────────────────

def commit_file(
    repo: Repository,
    branch_name: str,
    file_path: str,
    new_content: str,
    commit_message: str,
) -> None:
    """
    Update a single file on `branch_name` via the GitHub Contents API.
    Fetches the current file SHA first (required for updates).
    """
    try:
        existing = repo.get_contents(file_path, ref=branch_name)
        current_sha = existing.sha
    except GithubException:
        current_sha = None  # file doesn't exist yet (shouldn't happen in patch flows)

    encoded = base64.b64encode(new_content.encode("utf-8")).decode("utf-8")

    kwargs = dict(
        path=file_path,
        message=commit_message,
        content=encoded,
        branch=branch_name,
        committer=BOT_AUTHOR,
        author=BOT_AUTHOR,
    )
    if current_sha:
        kwargs["sha"] = current_sha

    repo.update_file(**kwargs) if current_sha else repo.create_file(**kwargs)
    logger.info("Committed patch to %s on branch '%s'", file_path, branch_name)


# ─── PR Body Builder ──────────────────────────────────────────────────────────

def build_pr_body(patches: list[PatchResult]) -> str:
    """
    Build a structured PR description that includes:
    – What broke and why
    – What was changed in each file
    – Migration guide links
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    unique_libs = sorted({p.hit.library for p in patches})
    unique_guides: dict[str, str] = {}
    for p in patches:
        if p.hit.library and p.hit.migration_guide:
            unique_guides[p.hit.library] = p.hit.migration_guide

    lines = [
        "## 🤖 PatchPilot — Automated Deprecation Fix",
        "",
        f"**Generated:** {now}  |  **Libraries updated:** {', '.join(f'`{l}`' for l in unique_libs)}",
        "",
        "---",
        "",
        "### What changed",
        "",
    ]

    # Group by file
    by_file: dict[str, list[PatchResult]] = defaultdict(list)
    for p in patches:
        by_file[p.hit.file_path].append(p)

    for file_path, file_patches in sorted(by_file.items()):
        lines.append(f"#### `{file_path}`")
        for p in file_patches:
            lines.append(
                f"- **[{p.hit.rule_id}]** {p.hit.description}  \n"
                f"  `{p.hit.deprecated_call}` → `{p.hit.replacement}` *(line {p.hit.lineno})*"
            )
        lines.append("")

    # Migration guides
    if unique_guides:
        lines += ["---", "", "### 📖 Migration guides", ""]
        for lib, url in sorted(unique_guides.items()):
            lines.append(f"- **{lib}:** [{url}]({url})")
        lines.append("")

    # Footer
    lines += [
        "---",
        "",
        "> **Verification:** Each patch passed `ast.parse()` syntax check and `ruff` "
        "lint check before this PR was opened.  ",
        "> Review, test, and merge at your own pace.",
        "",
        "*Powered by [PatchPilot](https://github.com/patchpilot) — "
        "never let silent SDK deprecations break production again.*",
    ]

    return "\n".join(lines)


# ─── Public Entry Point ───────────────────────────────────────────────────────

def open_pull_request(
    gh: Github,
    repo_full_name: str,
    patches: list[PatchResult],
    base_branch: Optional[str] = None,
) -> Optional[PRResult]:
    """
    Given a list of validated PatchResult objects, create a branch, commit all
    patched files, and open a single consolidated Pull Request.

    Args:
        gh:             Authenticated Github client (from github_client.py).
        repo_full_name: "owner/repo"
        patches:        Non-empty list of PatchResult objects.
        base_branch:    Branch to target (defaults to repo's default branch).

    Returns:
        PRResult on success, None if something irrecoverable goes wrong.
    """
    if not patches:
        logger.info("No patches to open a PR for.")
        return None

    repo = gh.get_repo(repo_full_name)
    base = base_branch or repo.default_branch

    # Build a unique branch name from rule IDs
    rule_ids = "_".join(sorted({p.hit.rule_id for p in patches}))[:40]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    branch_name = f"{BRANCH_PREFIX}{rule_ids}_{timestamp}"

    # Create the branch
    try:
        create_branch(repo, branch_name, base)
    except GithubException as exc:
        logger.error("Failed to create branch: %s", exc)
        return None

    # Group patches by file, keep last patch per file (in case of multiple hits)
    file_patches: dict[str, PatchResult] = {}
    for patch in patches:
        file_patches[patch.hit.file_path] = patch

    committed_files: list[str] = []
    for file_path, patch in file_patches.items():
        commit_msg = (
            f"fix({patch.hit.library}): {patch.diff_summary[:72]}\n\n"
            f"Rule: {patch.hit.rule_id}\n"
            f"See: {patch.hit.migration_guide}"
        )
        try:
            commit_file(
                repo,
                branch_name,
                file_path,
                patch.patched_full_source,
                commit_msg,
            )
            committed_files.append(file_path)
        except GithubException as exc:
            logger.error("Failed to commit %s: %s", file_path, exc)

    if not committed_files:
        logger.error("No files committed — aborting PR creation")
        return None

    # Build PR title
    unique_libs = sorted({p.hit.library for p in patches})
    pr_title = (
        f"fix: update deprecated {'/'.join(unique_libs)} API calls "
        f"({len(committed_files)} file{'s' if len(committed_files) > 1 else ''})"
    )

    pr_body = build_pr_body(patches)

    # Ensure label exists
    ensure_label(repo)

    # Open PR
    try:
        pr = repo.create_pull(
            title=pr_title,
            body=pr_body,
            head=branch_name,
            base=base,
        )
        try:
            pr.add_to_labels(LABEL_NAME)
        except GithubException:
            pass  # label add failure is non-fatal

        logger.info("Opened PR #%d: %s", pr.number, pr.html_url)
        return PRResult(
            pr_url=pr.html_url,
            branch_name=branch_name,
            files_patched=committed_files,
            pr_number=pr.number,
        )
    except GithubException as exc:
        logger.error("Failed to open PR: %s", exc)
        return None
