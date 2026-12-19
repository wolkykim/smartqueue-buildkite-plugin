# Security Policy

## Scope

SmartQueue runs inside Buildkite agent hooks using only the Python 3 standard library. It makes no external network calls, collects no telemetry, and strips signing/KMS variables before invoking `buildkite-agent pipeline upload --dry-run`.

## Reporting a Vulnerability

Please do not open a public issue for security vulnerabilities. Report them via [GitHub Private Vulnerability Reporting](https://github.com/wolkykim/smartqueue-buildkite-plugin/security/advisories/new) or contact [@wolkykim](https://github.com/wolkykim) directly.
