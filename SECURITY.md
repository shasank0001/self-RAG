# Security Policy

## Supported Versions

Security fixes are provided on the latest `main` branch and the most recent tagged release.

| Version | Supported |
| --- | --- |
| `main` / latest release | Yes |
| Older releases | No |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues or pull requests.**

Instead, please report them privately using GitHub Security Advisories:

1. Navigate to the repository's **Security** tab on GitHub.
2. Click **Report a vulnerability** to open a private advisory.
3. Provide as much detail as possible:
   - Affected component(s) and endpoint(s)
   - Reproduction steps or proof of concept
   - Expected impact and any suggested remediation

### Response Timeline

- **Acknowledgement:** within 72 hours
- **Initial triage & severity assessment:** within 7 days
- **Fix & coordinated disclosure:** prioritized based on severity; credit will be given to the reporter unless anonymity is requested

## Security Architecture & Deployment Hardening

When self-hosting Self-RAG Atlas outside local development (`APP_ENV=production` or a non-localhost `API_BASE_URL`):

- Set a strong, random **`LOCAL_AUTH_JWT_SECRET`** (when `AUTH_PROVIDER=local`) or configure **`AUTH_PROVIDER=oidc`** / **`AUTH_PROVIDER=clerk`**. Local fallback secrets are disabled outside local development.
- Set a strong Fernet key in **`CONNECTOR_ENCRYPTION_KEY`** (supports comma-separated keys via `MultiFernet` for zero-downtime key rotation).
- Keep **`CORS_ALLOWED_ORIGINS`** scoped to your exact frontend origin(s).
- Run behind TLS (HTTPS) and keep Postgres and Redis on private internal networks.
- Use read-only, bin-scoped API keys (`srk_*`) with expirations for MCP and A2A clients.
