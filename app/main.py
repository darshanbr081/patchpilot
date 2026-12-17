"""
app/main.py
─────────────────────────────────────────────────────────────────────────────
FastAPI webhook server.

Enhancements in this version:
  • Idempotency guard — in-memory set of processed commit SHAs prevents
    scanning the same push twice (e.g. rapid retries from GitHub).
  • Richer /health endpoint — returns version, uptime, last scan info.
  • installation_repositories event — handles repos added to existing installs.
  • Better logging of skipped/ignored events.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request, status
from dotenv import load_dotenv

from app.github_client import get_github_client
from app.scanner import scan_repository
from app.ast_extractor import extract_deprecations
from app.patcher import generate_patch
from app.pr_builder import open_pull_request

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger(__name__)

WEBHOOK_SECRET: str = os.environ["GITHUB_WEBHOOK_SECRET"]

# ─── App state ────────────────────────────────────────────────────────────────
_start_time   = time.time()
_last_scan: dict[str, str] = {}       # {repo_full_name: ISO timestamp}
_processed_deliveries: set[str] = set()  # delivery IDs already handled
MAX_DELIVERY_CACHE = 500               # keep memory bounded

app = FastAPI(
    title="PatchPilot",
    description="Automated deprecation & breaking-change PR bot",
    version="1.1.0",
)


# ─── HMAC Verification ────────────────────────────────────────────────────────

def verify_signature(payload_bytes: bytes, signature_header: str | None) -> None:
    if not signature_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Hub-Signature-256 header",
        )
    expected = "sha256=" + hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        msg=payload_bytes,
        digestmod=hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, signature_header):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )


# ─── Background Pipeline ──────────────────────────────────────────────────────

def run_scan_and_patch(
    installation_id: int,
    repo_full_name: str,
    ref: str,
    base_branch: str,
) -> None:
    """
    Full deprecation pipeline:
    1. Auth → 2. Scan → 3. AST extract → 4. LLM patch → 5. Open PR
    """
    logger.info(
        "Starting scan for %s (installation=%s, ref=%s)",
        repo_full_name, installation_id, ref,
    )

    try:
        gh   = get_github_client(installation_id)
        repo = gh.get_repo(repo_full_name)

        scan_results = scan_repository(repo, ref=ref)
        if not scan_results:
            logger.info("No deprecations found in %s", repo_full_name)
            _last_scan[repo_full_name] = datetime.now(timezone.utc).isoformat()
            return

        all_patches = []
        for scan_result in scan_results:
            hits = extract_deprecations(
                file_path=scan_result.repo_file.path,
                source_code=scan_result.raw_content,
                matched_rules=scan_result.matched_rules,
            )
            for hit in hits:
                patch = generate_patch(hit)
                if patch:
                    all_patches.append(patch)
                else:
                    logger.info(
                        "Patch discarded for [%s] in %s (all attempts failed)",
                        hit.rule_id, hit.file_path,
                    )

        _last_scan[repo_full_name] = datetime.now(timezone.utc).isoformat()

        if not all_patches:
            logger.info("No patches passed verification for %s", repo_full_name)
            return

        result = open_pull_request(
            gh=gh,
            repo_full_name=repo_full_name,
            patches=all_patches,
            base_branch=base_branch,
        )

        if result:
            logger.info("PR #%d opened for %s: %s", result.pr_number, repo_full_name, result.pr_url)
        else:
            logger.info("No new PR opened for %s (may already exist)", repo_full_name)

    except Exception as exc:  # noqa: BLE001
        logger.exception("Unhandled error in pipeline for %s: %s", repo_full_name, exc)


# ─── Delivery dedup ───────────────────────────────────────────────────────────

def _is_duplicate(delivery_id: str) -> bool:
    """Return True if this delivery was already processed."""
    if delivery_id in _processed_deliveries:
        return True
    _processed_deliveries.add(delivery_id)
    # Evict oldest entries if cache grows too large
    if len(_processed_deliveries) > MAX_DELIVERY_CACHE:
        oldest = next(iter(_processed_deliveries))
        _processed_deliveries.discard(oldest)
    return False


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.get("/health", summary="Health check")
async def health() -> dict[str, Any]:
    """Uptime, version, and last scan info."""
    uptime_s = int(time.time() - _start_time)
    uptime   = f"{uptime_s // 3600}h {(uptime_s % 3600) // 60}m {uptime_s % 60}s"
    return {
        "status":    "ok",
        "service":   "patchpilot",
        "version":   "1.1.0",
        "uptime":    uptime,
        "last_scans": _last_scan,
    }


@app.post("/webhook", summary="GitHub App webhook receiver", status_code=202)
async def webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None      = Header(default=None),
    x_github_delivery: str | None   = Header(default=None),
) -> dict[str, str]:
    payload_bytes = await request.body()
    verify_signature(payload_bytes, x_hub_signature_256)

    payload:  dict[str, Any] = json.loads(payload_bytes)
    event    = x_github_event    or "unknown"
    delivery = x_github_delivery or "unknown"

    logger.info("Received event '%s' (delivery=%s)", event, delivery)

    # Dedup: ignore replayed deliveries
    if _is_duplicate(delivery):
        logger.info("Duplicate delivery %s — ignoring", delivery)
        return {"status": "ignored", "reason": "duplicate delivery"}

    # ── New installation ───────────────────────────────────────────────────────
    if event == "installation" and payload.get("action") == "created":
        installation_id = payload["installation"]["id"]
        repos = payload.get("repositories", [])
        logger.info("New installation %s — %d repo(s) granted access", installation_id, len(repos))
        for repo_info in repos:
            background_tasks.add_task(
                run_scan_and_patch,
                installation_id=installation_id,
                repo_full_name=repo_info["full_name"],
                ref="HEAD",
                base_branch="main",
            )
        return {"status": "accepted", "event": "installation", "repos": str(len(repos))}

    # ── Repos added to existing installation ──────────────────────────────────
    if event == "installation_repositories" and payload.get("action") == "added":
        installation_id = payload["installation"]["id"]
        repos_added = payload.get("repositories_added", [])
        logger.info("Repos added to installation %s: %d", installation_id, len(repos_added))
        for repo_info in repos_added:
            background_tasks.add_task(
                run_scan_and_patch,
                installation_id=installation_id,
                repo_full_name=repo_info["full_name"],
                ref="HEAD",
                base_branch="main",
            )
        return {"status": "accepted", "event": "installation_repositories", "repos": str(len(repos_added))}

    # ── Push event ────────────────────────────────────────────────────────────
    if event == "push":
        installation_id = payload.get("installation", {}).get("id")
        if not installation_id:
            return {"status": "skipped", "reason": "no installation id"}

        repo_full_name: str = payload["repository"]["full_name"]
        ref: str            = payload.get("ref", "HEAD")
        base_branch: str    = payload["repository"].get("default_branch", "main")
        head_sha: str       = payload.get("after", "")

        pushed_branch = ref.replace("refs/heads/", "")
        if pushed_branch != base_branch:
            logger.info("Push to non-default branch '%s' — skipping", pushed_branch)
            return {"status": "skipped", "reason": "non-default branch"}

        # Idempotency: skip if we've already scanned this exact commit
        scan_key = f"{repo_full_name}:{head_sha}"
        if head_sha and scan_key in _processed_deliveries:
            logger.info("Already scanned commit %s — skipping", head_sha[:8])
            return {"status": "skipped", "reason": "already scanned"}
        if head_sha:
            _processed_deliveries.add(scan_key)

        background_tasks.add_task(
            run_scan_and_patch,
            installation_id=installation_id,
            repo_full_name=repo_full_name,
            ref=ref,
            base_branch=base_branch,
        )
        return {"status": "accepted", "event": "push", "repo": repo_full_name}

    logger.debug("Ignoring unhandled event '%s'", event)
    return {"status": "ignored", "event": event}
