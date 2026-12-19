# Security Policy

## Design

[docs/threat-model.md](docs/threat-model.md) describes how this version handles credentials, stale or replayed plans, write scope, and agent misuse, and which of those risks the code does not close. [ARCHITECTURE.md](ARCHITECTURE.md) is the plan, apply, and journal sequence.

## Reporting a vulnerability

Please report vulnerabilities privately using GitHub's
[private vulnerability reporting](https://github.com/jmamodeo/benchling-tools/security/advisories/new)
(Security Advisories). Do not open public issues for security problems. Expect an initial response within a few days.

## Handling credentials

- Never commit tokens, client IDs, client secrets, or real tenant data to this repository, issues, or pull requests.
- Configure [one MCP server per tenant](docs/setup.md). Supply `BENCHLING_TENANT_URL`, `BENCHLING_CLIENT_ID` and `BENCHLING_CLIENT_SECRET` through the client's server `env`, never in arguments, prompts, transcripts or issue reports.
- Literal secrets in configuration files are plaintext. Prefer private secret injection. Restrict access to the client configuration, process environment, backups and logs. Verify the configured tenant before sending credentials.
- The server keeps access tokens in memory and redacts credentials in errors and journals. This does not sanitize notebook data, files or client-side logs. Protect the tenant-specific state under `BENCHLING_TOOLS_HOME`, exported bundles, downloads and reports.
- Tenant hostnames, tenant slugs and `web_url` links are identifiers, not secrets. They are intentionally returned (for example in `meta.tenant_url` and record `web_url` fields) and stored in plans and journals, and redaction leaves them intact. Scrub them before sharing transcripts, journals or bundles outside your organization.
- Use a Read app for read-only clients. Limit project access and require the client to get approval before `changes_apply` and local file operations. A plan is not proof of consent.
- If a secret is exposed, rotate it in the Benchling Developer Console, replace it at the client and restart the server. Removing a server entry does not revoke the app's access.

## Supported versions

Only the latest released version receives security fixes.
