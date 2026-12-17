# Security Policy

## Supported versions

| Version | Supported |
| ------- | --------- |
| 1.x     | ✅ Yes    |

## Reporting a vulnerability

**Do not open a public GitHub issue for security vulnerabilities.**

Please report security issues by emailing **patchpilot-security@proton.me**.

Include:
- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

You will receive a response within **48 hours**. We will work with you to
understand and address the issue before any public disclosure.

## Scope

Security issues we care about most:

- **Webhook signature bypass** — anything that allows unsigned payloads to trigger scans
- **LLM prompt injection** — malicious code in a repo causing PatchPilot to execute arbitrary commands
- **Secret exposure** — env vars or private keys leaking in logs or PR bodies
- **Privilege escalation** — using PatchPilot's GitHub token to access repos beyond the granted scope

## Out of scope

- Vulnerabilities in third-party dependencies (report to those projects directly)
- Issues requiring physical access to the server
- Social engineering attacks

## Responsible disclosure

We follow a **90-day disclosure timeline**. After 90 days from the initial
report, the vulnerability may be publicly disclosed regardless of patch status,
unless we agree to an extension.
