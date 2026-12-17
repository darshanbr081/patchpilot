# 🤖 PatchPilot — Automated Deprecation & Breaking-Change PR Bot

[![License: MIT](https://img.shields.io/badge/License-MIT-7B61FF.svg)](LICENSE)
[![GitHub App](https://img.shields.io/badge/GitHub%20App-Install%20Free-7B61FF?logo=github)](https://github.com/apps/patchpilot)
[![Render](https://img.shields.io/badge/Deployed%20on-Render-7B61FF)](https://patchpilot-dly5.onrender.com/health)
[![Libraries](https://img.shields.io/badge/Libraries%20Watched-17-7B61FF)](rules/deprecations.json)
[![Rules](https://img.shields.io/badge/Deprecation%20Rules-84%2B-7B61FF)](rules/deprecations.json)

> **Never let silent SDK deprecations break production again.**
> PatchPilot is a GitHub App that monitors fast-moving Python dependencies,
> detects deprecated code via AST analysis, and automatically opens clean,
> syntax-verified Pull Requests before breaking changes hit production.

---

## ⚡ Install in 30 seconds

**[→ Install PatchPilot on GitHub Marketplace](https://github.com/apps/patchpilot)**

1. Click **Install**
2. Choose your repositories
3. PatchPilot scans immediately and opens PRs for any deprecated code it finds

No configuration required. Free for all public repositories.

---

## 🎯 The Problem

Engineering teams rely on rapidly evolving third-party SDKs. Every few weeks,
providers deprecate endpoints, rename parameters, or alter schemas:

- Developers waste hours reading changelogs and refactoring boilerplate.
- Outdated calls **silently fail** in production after routine dependency bumps.
- Existing AI coding tools focus on writing *new* features — almost none automate **ongoing SDK migrations**.

---

## 🏗️ How It Works

```text
┌─────────────────────┐      Daily Cron       ┌──────────────────────────┐
│  PyPI / GitHub      │ ────────────────────► │  Changelog Scraper       │
│  Release Notes      │                       │  (GitHub Actions)        │
└─────────────────────┘                       └────────────┬─────────────┘
                                                           │ Extracts Breaking
                                                           │ Change Rules (JSON)
                                                           ▼
┌─────────────────────┐    Push / Install     ┌──────────────────────────┐
│  Your GitHub Repo   │ ────────────────────► │  FastAPI Webhook Server  │
│  (requirements.txt) │                       │  (Render Free Tier)      │
└─────────────────────┘                       └────────────┬─────────────┘
                                                           │
                                              ┌────────────▼─────────────┐
                                              │  AST Scanner & Patcher   │
                                              │  1. Locate line numbers  │
                                              │  2. LLM scoped rewrite   │
                                              │  3. ast.parse() verify   │
                                              └────────────┬─────────────┘
                                                           │
                                                           ▼
                                              ┌──────────────────────────┐
                                              │  GitHub API PR Creator   │
                                              │  (Creates branch & PR)   │
                                              └──────────────────────────┘
```

### Three Safety Gates (No Noisy PRs)

Every patch must pass three gates before a PR is opened:

1. **AST-Scoped Context** — Python's `ast` module finds the exact `lineno` of deprecated calls. Only 15–30 lines are sent to the LLM — preventing full-file rewrites and saving 90%+ in token costs.
2. **Syntax Verification** — Generated patches must pass `ast.parse()` in memory. Failed patches are silently discarded.
3. **Lint Check** — Each patch runs through `ruff` before the branch is created. Only clean code gets committed.

---

## 📦 Supported Libraries (84+ rules)

| Library | Rules | Key Deprecations |
|---|---|---|
| `openai` | 7 | ChatCompletion, Embedding, Image, api_key → client SDK |
| `langchain` | 8 | All major module moves (chat_models, embeddings, vectorstores) |
| `pydantic` | 8 | .dict(), .json(), validator, Config, parse_obj → v2 API |
| `sqlalchemy` | 6 | session.query(), engine.execute(), declarative_base → v2 |
| `django` | 8 | ugettext, url(), force_text, is_safe_url |
| `flask` | 6 | before_first_request, flask.ext, escape, Markup |
| `numpy` | 9 | np.bool, np.int, np.float, np.complex, in1d, row_stack |
| `pandas` | 10 | DataFrame.append(), iteritems, Panel, inplace |
| `celery` | 5 | BROKER_URL, CELERY_RESULT_BACKEND, task decorator |
| `aiohttp` | 4 | ClientSession context manager, request.GET/POST |
| `httpx` | 3 | proxies → mounts, allow_redirects → follow_redirects |
| `pytest` | 4 | warns(None), pytest.config, approx |
| `transformers` | 4 | use_fast, device=-1, fp16_opt_level, max_length |
| `stripe` | 4 | api_key, Customer, PaymentIntent, Charge → StripeClient |
| `boto3` | 2 | client/resource region_name → Session |
| `anthropic` | 1 | completion() → messages.create() |
| `requests` | 1 | verify=False → certifi |

New rules are added automatically every day via the changelog scraper.

---

## 💰 Pricing

| Plan | Price | Features |
|---|---|---|
| **Open Source** | **Free forever** | Unlimited PRs on public repos |
| **Startup Pro** | **$29/month** | Up to 5 private repos, Slack alerts, priority scanning |
| **Team Scale** | **$79/month** | Unlimited private repos, custom SDK rules |

---

## 🛠️ Tech Stack

| Layer | Technology |
|---|---|
| Backend | Python 3.11, FastAPI, Uvicorn |
| GitHub Integration | PyGithub, PyJWT, GitHub REST API |
| Code Analysis | Python `ast` (built-in) + `ruff` |
| AI Patch Generation | Groq API (free tier) |
| Deployment | Render free tier |
| Rule Storage | JSON in repo + daily GitHub Actions cron |

---

## 🚀 Self-Hosting

```bash
git clone https://github.com/darshanbr081/patchpilot.git
cd patchpilot
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
# Fill in .env with your GitHub App credentials and Groq API key
uvicorn app.main:app --port 8000
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full local setup guide.

---

## 📄 License

MIT License — see [LICENSE](LICENSE)

---

## 🤝 Contributing

Contributions welcome! The easiest way to contribute is adding deprecation rules
for libraries you use. See [CONTRIBUTING.md](CONTRIBUTING.md).

---

*Built to keep open-source and startup codebases clean, modern, and production-ready.*
