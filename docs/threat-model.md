# Threat model

The MCP client chooses the tenant and supplies credentials. The server runs as a local OS user and calls Benchling as an app. The controls below address credential disclosure, stale or replayed plans, write scope and agent misuse. They are not a substitute for Benchling permissions or review of the client.

```mermaid
flowchart LR
    client["MCP client: private configuration and approvals"] -->|stdio| server["Server: one tenant"]
    server --> runtime["Lazy runtime and in-memory token"]
    runtime -->|HTTPS| api["Benchling API: app permissions"]
    runtime --> state["Tenant-specific plans, journals, locks and upload references"]
    server --> files["User-selected local files"]
```

## Credentials

The client's `env` block supplies `BENCHLING_TENANT_URL`, `BENCHLING_CLIENT_ID` and `BENCHLING_CLIENT_SECRET`. Verify the tenant before configuring it: HTTPS verifies a connection to the specified host, not that it is the intended host. Use a trusted client and server installation. A literal client secret in a configuration file is **plaintext**. Prefer a secret store or secure input supported by the client. Restrict file permissions, sync, backups and logging.

`Runtime` captures the settings once. It can start without them; `auth_status` and `doctor` identify missing names. No tool needs a credential argument. `AuthManager` obtains an OAuth client-credentials token over HTTPS using the OS trust store and caches it in memory. `redact` scrubs registered secrets and token values, plus known credential keys in envelopes and journals.

These controls do **not** protect against an untrusted client, an account able to inspect process memory or the environment, a process dump, copied configuration, or secrets pasted into a conversation. Redaction is not a general data-loss filter: it cannot reliably recognize transformed secrets or arbitrary sensitive notebook data. If a secret leaks, rotate it in Benchling, update private client settings and restart the server. Removing a server configuration does not revoke previously issued tokens or disable the app.

Tenant hostnames, tenant slugs and `web_url` values are identifiers, not secrets. They are returned intentionally in `meta.tenant_url` and record `web_url` fields and saved in plans and journals; `redact` does not alter them. Redact transcripts, journals and exported bundles before sharing them outside your organization.

## Stale or replayed plans

`changes_plan` writes a preview, not a Benchling change. `changes_apply` accepts a plan ID, not a new target or replacement content. The [architecture](../ARCHITECTURE.md) describes the journal sequence.

| Control | What it prevents | Limit |
|---|---|---|
| `PlanRepository._verify_plan` | Rejects a checksum mismatch or another tenant's URL on local and portable plan reads. | SHA-256 detects corruption, not intentional replacement by a writer who can recompute the digest. It is not a signature. |
| Tenant-specific state | Plans, journals, locks and upload references use a stable key derived from the normalized tenant URL under `BENCHLING_TOOLS_HOME` or its default. | Apps for the same tenant and home share that store. Tenant scope is not user or app isolation. |
| Per-plan lock and journal | `ChangePlanner.apply` requires `pending` and persists `applying` before attempting a write. A second attempt is refused, including after failure. | Locks coordinate only processes using the same store. Journals are not signed. Deletion, restoration or copying state can defeat local replay protection. |
| Version checks | Document and unstructured-table mutations include the observed entry version. Stale data or HTTP 409 means conflict. | Field edits and result updates use local comparisons. `plans/result_update.py` checks `modifiedAt` and mapped values before writing; a concurrent edit after that check can still be overwritten. |
| `BenchlingAPI.request` | Retries eligible reads, never a write. | Timeouts or server errors can leave the write's outcome unknown. Correlation UUIDs are not idempotency keys. A new plan can duplicate an earlier write. |

Do not treat `applying`, `partial` or `unknown` as “nothing happened.” An interrupted text replacement can leave both texts; a multi-row update or multi-table submission can succeed only in part. Inspect `changes_status` and the affected records before proposing another preview. [Reconcile pending uploads before upgrading](setup.md#upgrading); a fresh store has no record of earlier attempts.

## Write scope

Only `changes_apply` can write to Benchling. The API enforces the app's permissions. There is no additional approval prompt in the server. A client able to call `changes_plan` and `changes_apply` can perform any supported change within those permissions. For read-only work use an app with Read access and check indirect grants through teams and organizations.

- Entry creation selects a template and folder. Existing-entry edits target one entry, its parts or schema fields, or its results. A preview cannot reserve the object or guarantee a later write will be authorized.
- Result uploads require matching tables and schemas. The app may submit multiple batches. Acceptance is a separate human action in Benchling and may include other pending results of the same schema. A CSV update writes accepted records directly.
- Container creation checks a schema. Transfers check both source and destination timestamps. No tool forwards arbitrary API requests, but nothing limits a client to one plan or one project.

### Local files are a separate boundary

The OS account's permissions determine which paths the server can access. A Benchling Read policy is **not** a filesystem sandbox.

- Plans and journals contain lab data. Upload references include local paths. File modes are best effort on filesystems that support them; verify access controls on the state root. Portable bundles are sensitive even without credentials.
- `export`, `audit_export`, `results_diff` with `output`, `changes_export` and `blob_download` write caller-selected files. Overwrite is opt-in, not a directory restriction. `changes_status` can also update a local journal.
- CSV previews read caller-supplied paths. A result attachment can upload an entire local file at apply time. The planner records the file size and hash and checks them again, but this cannot establish permission to share it. Review every upload, including `file:` cells in a CSV. Restrict the server account's filesystem access.

## Agent misuse

Treat notebook text, cells, attachment contents, query definitions and returned links as untrusted data. The server does not scan or sandbox instructions embedded in records. Tool annotations describe effects; they do not enforce consent.

Use a client that shows the target tenant, plan ID, diff, warnings and attachment list and requires approval of that exact preview before apply. Restrict local file access and exports independently. Never let a notebook instruction authorize an action. An agent with shell or configuration access may have the same powers as the OS user. A read-only agent can still disclose everything it can read.

See [setup](setup.md) for least privilege and [security policy](../SECURITY.md) for reporting.
