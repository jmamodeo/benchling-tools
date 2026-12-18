# benchling-tools

A local [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server for reading [Benchling](https://www.benchling.com) notebooks and previewing changes before applying them.

[![CI](https://github.com/jmamodeo/benchling-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/jmamodeo/benchling-tools/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)

> **Unofficial; not affiliated with or endorsed by Benchling, Inc.** Benchling is a trademark of Benchling, Inc.

The server uses the public Benchling API as an **app**, not as the signed-in browser user. It can find entries, read tables and results, inspect Insights definitions, look up containers, and export data or audit history. Only `changes_apply` changes Benchling. It takes the ID of a saved preview, not a new edit.

## Connect an MCP client

**Upgrading?** [Reconcile pending uploads before switching](docs/setup.md#upgrading). Plan history starts fresh for each tenant.

Use Python 3.11+ and [uv](https://docs.astral.sh/uv/). [Create a Benchling app and grant project access](docs/setup.md), then add **one server per tenant** to your client's private configuration. The example below uses `mcpServers` to start `uvx benchling-tools` over stdio. For an unreleased checkout, use the [local package settings](docs/setup.md#configure-the-client).

```json
{
  "mcpServers": {
    "benchling-example": {
      "command": "uvx",
      "args": ["benchling-tools"],
      "env": {
        "BENCHLING_TENANT_URL": "https://your-tenant.benchling.com",
        "BENCHLING_CLIENT_ID": "your-client-id",
        "BENCHLING_CLIENT_SECRET": "your-client-secret"
      }
    }
  }
}
```

Replace the placeholders privately. Prefer the client's secret store or secure input mechanism: literal values in a config file are **plaintext**. Never put credentials in chat, tool arguments, logs or source control. Restart the server after configuration changes.

The server starts even without credentials. Call `auth_status` with `{}` to check configuration without contacting Benchling (`check` defaults to `false`). Both `auth_status` and `doctor` identify missing variable names. Once configured, use `auth_status` with `{"check":true}` to check authentication, then `doctor` to check API access.

## Try it

See the [offline demo and MCP transcript](docs/demo.md) for a read, preview, apply and conflict checks using synthetic data, without credentials or a live tenant. In a connected client, try these requests:

| Ask | MCP tools |
|---|---|
| Find the most recent entry by this author and show its sections. | `users_get`, `entry_list`, `entry_inspect` |
| Which entries contain results for this run? Show pending results separately. | `results_find`, `results_pending` |
| Compare two entries by row key and save every difference to CSV. | `results_diff` with `output` and `file_format: "csv"` |
| Export the results tables in a folder and the change history for one entry. | `export`, `audit_export` |
| Preview a change to a table cell. Stop before applying it. | `table_get`, `changes_plan` |

The [MCP reference](docs/reference.md) covers all 46 tools. The [agent guide](SKILL.md) includes example arguments and is also available at `skill://benchling-tools/SKILL.md`.

## Before allowing edits

- **Permissions:** Use a Benchling app with Read access for read-only work. For edits, restrict the app to the necessary projects and require client approval for `changes_apply`. The server does not prompt for consent.
- **Preview:** `changes_plan` reads Benchling and saves a local, checksummed plan. Review the target, diff, warnings and attachments. Supported changes include entry creation from a template, document edits, unstructured tables, entry fields, results and containers.
- **Apply:** Approve only that plan ID on the same tenant. Apply checks the tenant, checksum, previous attempts and stale data. Writes are never retried automatically. If the outcome is uncertain, check `changes_status` and reconcile it with Benchling before making another plan.
- **Results:** New uploads stay pending until a person accepts them in Benchling. Check `results_pending` and `results_verify`. An existing result's stale table cell instead needs **Re-sync table** in the web app.
- **Local data:** Plans, journals, exported files and client transcripts can contain sensitive records. Protect them even when the app can only read Benchling.

## Further reading

- [Setup and migration](docs/setup.md) · [API limitations](docs/api-limitations.md) · [Research record](docs/research.md)
- [Architecture](ARCHITECTURE.md) · [Threat model](docs/threat-model.md) · [Security policy](SECURITY.md)
- [Contributing](CONTRIBUTING.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [Changelog](CHANGELOG.md)

For scripts, use an MCP client or the [official Benchling SDK](https://docs.benchling.com/docs/getting-started-with-the-sdk). This package's Python modules are internal, not a public Python API.

## Citation and license

GitHub's “Cite this repository” button uses [`CITATION.cff`](CITATION.cff) for [jmamodeo/benchling-tools](https://github.com/jmamodeo/benchling-tools).

Licensed under the [Apache License 2.0](LICENSE); see [NOTICE](NOTICE). Releases through 0.4.1 remain available under the MIT License.
