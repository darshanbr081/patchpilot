"""
app/main.py
─────────────────────────────────────────────────────────────────────────────
FastAPI webhook server — the entry point for all GitHub App events.

Responsibilities:
  • Expose POST /webhook — receives and verifies GitHub webhook payloads.
  • Verify the HMAC-SHA256 signature (X-Hub-Signature-256 header) on every
    request; reject invalid or missing signatures with 401.
  • Respond to GitHub within its 10-second timeout by offloading all heavy
    work (scan → patch → PR) to FastAPI BackgroundTasks.
  • Handle two event types:
      – installation         → new user installed the App
      – push                 → code pushed; trigger deprecation scan
  • Expose GET /health for uptime monitoring on Render/Railway free tier.

Environment variables required (see .env.example):
  GITHUB_APP_ID, GITHUB_WEBHOOK_SECRET, GITHUB_PRIVATE_KEY_PATH, LLM_API_KEY
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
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

app = FastAPI(
    title="PatchPilot",
    description="Automated deprecation & breaking-change PR bot",
    version="1.0.0",
)


# ─── HMAC Verification ────────────────────────────────────────────────────────

def verify_signature(payload_bytes: bytes, signature_header: str | None) -> None:
    """
    Raise HTTP 401 if the GitHub webhook signature is missing or invalid.

    GitHub signs every payload with HMAC-SHA256 using the webhook secret:
        X-Hub-Signature-256: sha256=<hex_digest>
    """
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
    Full deprecation pipeline executed in a background task:
      1. Authenticate with GitHub as the installation.
      2. Scan repo for deprecated Python files.
      3. Run AST extraction on each flagged file.
      4. Generate and validate patches via LLM.
      5. Open a consolidated PR if any patches pass both gates.
    """
    logger.info(
        "Starting scan for %s (installation=%s, ref=%s)",
        repo_full_name, installation_id, ref,
    )

    try:
        gh = get_github_client(installation_id)
        repo = gh.get_repo(repo_full_name)

        # Step 1 — scan for files with deprecated usage
        scan_results = scan_repository(repo, ref=ref)
        if not scan_results:
            logger.info("No deprecations found in %s — nothing to do.", repo_full_name)
            return

        # Step 2 — AST extraction + patch generation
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
                        "Patch discarded for [%s] in %s (failed verification)",
                        hit.rule_id, hit.file_path,
                    )

        if not all_patches:
            logger.info(
                "No patches passed verification for %s — no PR opened.", repo_full_name
            )
            return

        # Step 3 — open a single consolidated PR
        result = open_pull_request(
            gh=gh,
            repo_full_name=repo_full_name,
            patches=all_patches,
            base_branch=base_branch,
        )

        if result:
            logger.info(
                "PR #%d opened for %s: %s", result.pr_number, repo_full_name, result.pr_url
            )
        else:
            logger.error("PR creation failed for %s", repo_full_name)

    except Exception as exc:  # noqa: BLE001
        logger.exception("Unhandled error in pipeline for %s: %s", repo_full_name, exc)


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.get("/health", summary="Health check")
async def health() -> dict[str, str]:
    """Used by Render/Railway free tier to verify the service is alive."""
    return {"status": "ok", "service": "patchpilot"}


@app.post("/webhook", summary="GitHub App webhook receiver", status_code=202)
async def webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
    x_github_delivery: str | None = Header(default=None),
) -> dict[str, str]:
    """
    Receive GitHub App webhook events.

    Returns 202 Accepted immediately so GitHub doesn't retry after its
    10-second timeout. Actual work runs in a BackgroundTask.
    """
    payload_bytes = await request.body()

    # Verify signature first — reject anything unsigned
    verify_signature(payload_bytes, x_hub_signature_256)

    payload: dict[str, Any] = json.loads(payload_bytes)
    event = x_github_event or "unknown"
    delivery = x_github_delivery or "unknown"

    logger.info("Received event '%s' (delivery=%s)", event, delivery)

    # ── App Installation ───────────────────────────────────────────────────────
    if event == "installation" and payload.get("action") == "created":
        installation_id = payload["installation"]["id"]
        repos = payload.get("repositories", [])
        logger.info(
            "New installation %s — %d repo(s) granted access", installation_id, len(repos)
        )
        for repo_info in repos:
            background_tasks.add_task(
                run_scan_and_patch,
                installation_id=installation_id,
                repo_full_name=repo_info["full_name"],
                ref="HEAD",
                base_branch="main",
            )
        return {"status": "accepted", "event": "installation", "repos": str(len(repos))}

    # ── Push Event ────────────────────────────────────────────────────────────
    if event == "push":
        installation_id = payload.get("installation", {}).get("id")
        if not installation_id:
            logger.warning("Push event missing installation ID — skipping")
            return {"status": "skipped", "reason": "no installation id"}

        repo_full_name: str = payload["repository"]["full_name"]
        ref: str = payload.get("ref", "HEAD")
        base_branch: str = payload["repository"].get("default_branch", "main")

        # Only scan pushes to the default branch (main/master)
        pushed_branch = ref.replace("refs/heads/", "")
        if pushed_branch != base_branch:
            logger.info(
                "Push to non-default branch '%s' — skipping scan", pushed_branch
            )
            return {"status": "skipped", "reason": "non-default branch"}

        background_tasks.add_task(
            run_scan_and_patch,
            installation_id=installation_id,
            repo_full_name=repo_full_name,
            ref=ref,
            base_branch=base_branch,
        )
        return {"status": "accepted", "event": "push", "repo": repo_full_name}

    # ── Unhandled Events ──────────────────────────────────────────────────────
    logger.debug("Ignoring unhandled event '%s'", event)
    return {"status": "ignored", "event": event}
