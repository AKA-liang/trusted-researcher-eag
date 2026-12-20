# Security Policy

Trusted Researcher EAG is a proprietary research platform with a publicly visible repository.

## Supported Versions

Security review and fixes are handled on the active `main` branch and current
release-candidate pull requests.

## Reporting a Vulnerability

Use GitHub private vulnerability reporting if available. Otherwise, request a
private contact channel before sharing sensitive details. Issues are public. Do not include live API
keys, browser session files, private data exports, or third-party credentials
in issue text, screenshots, logs, commits, or pull request comments.

## Sensitive Data Handling

- Keep `.env`, `.env.*`, browser session state, local task outputs, and runtime
  artifacts out of git.
- Use `.env.example` only for empty placeholder variable names.
- Redact query-string credentials and authorization headers from logs and saved
  evidence.
- Treat user-authorized browser sessions as local secrets and mount them
  read-only when running containers.
