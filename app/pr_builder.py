"""
app/pr_builder.py
─────────────────────────────────────────────────────────────────────────────
GitHub PR creator.

Enhancements in this version:
  • Idempotency guard — checks for an existing open patchpilot PR covering
    the same set of rule IDs before creating a new branch/PR.
  • Uses apply_patches_sequentially from patcher.py so multi-patch files
    have all fixes applied together (not independently).
  • Cleaner PR title: lists actual library names and file count.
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

from app.patcher import PatchResult, apply_patches_sequentially

logger = logging.getLogger(__name__)


# ─── Config ───────────────────────────────────────────────────────────────────

BRANCH_PREFIX     = "patchpilot/"
LABEL_NAME        = "patchpilot"
LABEL_COLOR       = "7B61FF"
LABEL_DESCRIPTION = "Automated deprecation fix by PatchPilot"
BOT_AUTHOR        = InputGitAuthor("PatchPilot Bot", "bot@patchpilot.dev")


# ─── Data Model ───────────────────────────────────────────────────────────────

@dataclass
class PRResult:
    pr_url: str
    branch_name: str
    files_patched: list[str]
    pr_number: int


# ─── Idempotency Guard ────────────────────────────────────────────────────────

def find_existing_pr(repo: Repository, rule_ids: set[str]) -> Optional[str]:
    """
    Return the URL of an existing open patchpilot PR that covers the same
    rule IDs, or None if no such PR exists.
    """
    try:
        open_prs = repo.get_pulls(state="open", base=repo.default_branch)
        for pr in open_prs:
            if not pr.head.ref.startswith(BRANCH_PREFIX):
                continue
            # Branch name encodes the rule IDs: patchpilot/<ids>_<timestamp>
            branch_part = pr.head.ref[len(BRANCH_PREFIX):]
            # Strip trailing timestamp (last segment after final underscore group)
            # e.g. "langchain-001_openai-004_20261217091407" → ids part
            parts = branch_part.rsplit("_", 1)
            if len(parts) == 2 and parts[1].isdigit():
                branch_rules = set(parts[0].split("_"))
                if branch_rules == rule_ids:
                    logger.info(
                        "Found existing open PR #%d covering same rules — skipping",
                        pr.number,
                    )
                    return pr.html_url
    except GithubException as exc:
        logger.warning("Could not check existing PRs: %s", exc)
    return None


# ─── Label Helper ─────────────────────────────────────────────────────────────

def ensure_label(repo: Repository) -> None:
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
    base_branch = repo.get_branch(base_ref)
    base_sha    = base_branch.commit.sha
    try:
        repo.create_git_ref(ref=f"refs/heads/{branch_name}", sha=base_sha)
        logger.info("Created branch '%s' at SHA %s", branch_name, base_sha[:8])
    except GithubException as exc:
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
    try:
        existing    = repo.get_contents(file_path, ref=branch_name)
        current_sha = existing.sha
    except GithubException:
        current_sha = None

    encoded = base64.b64encode(new_content.encode("utf-8")).decode("utf-8")
    kwargs  = dict(
        path=file_path, message=commit_message, content=encoded,
        branch=branch_name, committer=BOT_AUTHOR, author=BOT_AUTHOR,
    )
    if current_sha:
        kwargs["sha"] = current_sha

    repo.update_file(**kwargs) if current_sha else repo.create_file(**kwargs)
    logger.info("Committed patch to %s on branch '%s'", file_path, branch_name)


# ─── PR Body Builder ──────────────────────────────────────────────────────────

def build_pr_body(patches: list[PatchResult]) -> str:
    now          = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    unique_libs  = sorted({p.hit.library for p in patches})
    unique_guides: dict[str, str] = {
        p.hit.library: p.hit.migration_guide
        for p in patches if p.hit.migration_guide
    }

    lines = [
        "## 🤖 PatchPilot — Automated Deprecation Fix",
        "",
        f"**Generated:** {now}  |  "
        f"**Libraries updated:** {', '.join(f'`{l}`' for l in unique_libs)}",
        "",
        "---",
        "",
        "### What changed",
        "",
    ]

    by_file: dict[str, list[PatchResult]] = defaultdict(list)
    for p in patches:
        by_file[p.hit.file_path].append(p)

    for file_path, file_patches in sorted(by_file.items()):
        lines.append(f"#### `{file_path}`")
        for p in file_patches:
            lines.append(
                f"- **[{p.hit.rule_id}]** {p.hit.description}  \n"
                f"  `{p.hit.deprecated_call}` → `{p.hit.replacement}` "
                f"*(line {p.hit.lineno})*"
            )
        lines.append("")

    if unique_guides:
        lines += ["---", "", "### 📖 Migration guides", ""]
        for lib, url in sorted(unique_guides.items()):
            lines.append(f"- **{lib}:** [{url}]({url})")
        lines.append("")

    lines += [
        "---",
        "",
        "> **Verification:** Each patch passed `ast.parse()` syntax check and "
        "`ruff` lint check before this PR was opened.  ",
        "> Review, test, and merge at your own pace.",
        "",
        "*Powered by [PatchPilot](https://github.com/darshanbr081/patchpilot) — "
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
    Given validated patches, open one consolidated PR.
    Skips if an identical open patchpilot PR already exists.
    Applies multiple patches to the same file sequentially.
    """
    if not patches:
        logger.info("No patches to open a PR for.")
        return None

    repo = gh.get_repo(repo_full_name)
    base = base_branch or repo.default_branch

    rule_ids   = {p.hit.rule_id for p in patches}
    rule_slug  = "_".join(sorted(rule_ids))[:40]
    timestamp  = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    branch_name = f"{BRANCH_PREFIX}{rule_slug}_{timestamp}"

    # Idempotency: skip if same rules already have an open PR
    existing_url = find_existing_pr(repo, rule_ids)
    if existing_url:
        logger.info("Skipping PR creation — existing PR: %s", existing_url)
        return None

    try:
        create_branch(repo, branch_name, base)
    except GithubException as exc:
        logger.error("Failed to create branch: %s", exc)
        return None

    # Apply patches sequentially per file (fixes multi-patch bug)
    final_sources = apply_patches_sequentially(patches)

    committed_files: list[str] = []
    for file_path, final_source in final_sources.items():
        # Build combined commit message for this file
        file_patches = [p for p in patches if p.hit.file_path == file_path]
        rule_summary = "; ".join(p.hit.rule_id for p in file_patches)
        lib_name = file_patches[0].hit.library if file_patches else "unknown"
        migration = file_patches[0].hit.migration_guide if file_patches else ""
        commit_msg = (
            f"fix({lib_name}): apply deprecation patches [{rule_summary}]\n\n"
            f"See: {migration}"
        )
        try:
            commit_file(repo, branch_name, file_path, final_source, commit_msg)
            committed_files.append(file_path)
        except GithubException as exc:
            logger.error("Failed to commit %s: %s", file_path, exc)

    if not committed_files:
        logger.error("No files committed — aborting PR creation")
        return None

    unique_libs = sorted({p.hit.library for p in patches})
    pr_title = (
        f"fix: update deprecated {'/'.join(unique_libs)} API calls "
        f"({len(committed_files)} file{'s' if len(committed_files) > 1 else ''})"
    )

    ensure_label(repo)

    try:
        pr = repo.create_pull(
            title=pr_title,
            body=build_pr_body(patches),
            head=branch_name,
            base=base,
        )
        try:
            pr.add_to_labels(LABEL_NAME)
        except GithubException:
            pass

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
