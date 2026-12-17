"""
app/github_client.py
─────────────────────────────────────────────────────────────────────────────
GitHub App authentication helpers.

Responsibilities:
  • Generate a short-lived JWT signed with the App's RSA private key.
  • Exchange that JWT for a per-installation access token (valid 1 hour).
  • Return an authenticated PyGithub `Github` instance ready for API calls.

Environment variables required (see .env.example):
  GITHUB_APP_ID            – numeric App ID
  GITHUB_PRIVATE_KEY_PATH  – path to the .pem private key file
"""

from __future__ import annotations

import os
import time
import logging
from pathlib import Path

import jwt                      # PyJWT
from github import Github, GithubIntegration
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


# ─── Config ───────────────────────────────────────────────────────────────────

APP_ID: int = int(os.environ["GITHUB_APP_ID"])
_pem_path = Path(os.environ.get("GITHUB_PRIVATE_KEY_PATH", "./private-key.pem"))


def _load_private_key() -> str:
    """
    Read the RSA private key — from env var (production/Render) or file (local dev).
    Set GITHUB_PRIVATE_KEY env var to the full PEM content for deployed environments.
    """
    # Production: key stored directly in environment variable
    key_from_env = os.environ.get("GITHUB_PRIVATE_KEY", "")
    if key_from_env:
        # Render stores multiline env vars with literal \n — normalize them
        return key_from_env.replace("\\n", "\n")

    # Local dev: key stored in a .pem file
    if not _pem_path.exists():
        raise FileNotFoundError(
            f"GitHub App private key not found at: {_pem_path.resolve()}\n"
            "Either set GITHUB_PRIVATE_KEY env var or download the .pem file."
        )
    return _pem_path.read_text()


# ─── JWT Generation ───────────────────────────────────────────────────────────

def generate_app_jwt() -> str:
    """
    Create a 10-minute GitHub App JWT.

    GitHub requires:
      iat  = now - 60 s  (clock-skew buffer)
      exp  = now + 600 s (10-minute maximum)
      iss  = App ID
    """
    private_key = _load_private_key()
    now = int(time.time())
    payload = {
        "iat": now - 60,
        "exp": now + (10 * 60),
        "iss": APP_ID,
    }
    token = jwt.encode(payload, private_key, algorithm="RS256")
    logger.debug("Generated GitHub App JWT (expires in ~10 min)")
    return token


# ─── Installation Token ───────────────────────────────────────────────────────

def get_installation_token(installation_id: int) -> str:
    """
    Exchange the App JWT for a per-installation access token.

    The token is valid for 1 hour and scoped to the repositories the
    user granted access to during installation.
    """
    app_jwt = generate_app_jwt()
    integration = GithubIntegration(APP_ID, _load_private_key())
    token_obj = integration.get_access_token(installation_id)
    logger.info("Obtained installation access token for installation %s", installation_id)
    return token_obj.token


# ─── Authenticated Github Client ──────────────────────────────────────────────

def get_github_client(installation_id: int) -> Github:
    """
    Return a fully authenticated `Github` instance for the given installation.

    Usage:
        gh = get_github_client(installation_id)
        repo = gh.get_repo("owner/repo")
    """
    token = get_installation_token(installation_id)
    return Github(token)
