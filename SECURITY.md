# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| 1.2.x   | Yes       |
| 1.1.x   | Security fixes only |
| < 1.1.0 | No        |

## Security Design Principles

1. **Fail-Closed Console Authentication**: In Live mode (`FT_WEB_DEMO_MODE=false`), `ft-web` refuses logins and write endpoints whenever `FT_WEB_ADMIN_PASSWORD` is unset. Sessions use HMAC-SHA256 signed `HttpOnly`, `SameSite=Lax` cookies with sliding-window login rate limiting.
2. **Least-Privilege Containers**: Both `ft-web` and `ft-worker` run as non-root (`1000:1000`) with `cap_drop: [ALL]`, `no-new-privileges:true`, and zero Docker socket access.
3. **Loopback-First Exposure**: Default port bindings target `127.0.0.1` unless `FT_HOST_LAN_IP` is explicitly configured. Always place `ft-web` behind HTTPS/TLS if accessed outside a trusted LAN.
4. **Zero Plaintext Secrets in Repo**: All tokens, passwords, cookies, and personal paths stay in gitignored runtime files (`.env`, `.admin_pw`, `.openlist_token`). Automated CI and `scripts/ft_contract_lint.py` enforce zero secret leaks and zero hardcoded host paths.

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities. Report privately via GitHub Security Advisories on this repository with reproduction steps and affected version. We aim to acknowledge reports within 72 hours.
