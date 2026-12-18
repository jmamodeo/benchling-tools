# Set up Benchling over MCP

The MCP client starts one local stdio server per tenant. Benchling sees the **app's** permissions and audit identity, not those of the signed-in browser user. The app uses the OAuth [client-credentials grant](https://docs.benchling.com/docs/authentication); personal API keys and delegated login are not supported.

## Upgrading

1. **Before switching, reconcile pending uploads and uncertain writes using the previous installation.** Check submitted tasks and records against the original journals. Have a person review pending results in Benchling. Retain any records needed for audit or follow-up in an approved private location. An empty new history does not mean an old write failed.
2. Replace the previous launcher and saved environment selection with the [client configuration](#configure-the-client) below. The server starts directly. Migrate scripts to MCP `tools/call` requests with named JSON arguments (see the [examples](../SKILL.md)) or the [official Python SDK](https://docs.benchling.com/docs/getting-started-with-the-sdk). Neither a compatibility CLI nor a public Python API is provided.
3. **Start fresh.** The new server does not import, move or delete old files or keychain entries. It does not read credentials from them. Manage those copies separately according to your retention policy. Recreate any unexecuted previews with `changes_plan` and review them again. Do not copy old plans into the new state directory or resubmit an upload to recover its history.
4. Review client approvals and Benchling permissions before reconnecting. There is no server-side approval prompt. Use a Read app for read-only work.

## Create and install an app

A tenant admin must grant [Developer Platform access](https://help.benchling.com/hc/en-us/articles/9714802977805-Access-Benchling-s-Developer-Platform-and-Documentation-Base) under Tenant Admin Console → Users → Manage application access. See [Getting started with Benchling apps](https://docs.benchling.com/docs/getting-started-benchling-apps).

1. Open Feature Settings → Developer Console → Apps. Create a private app for your tenant with a name and description.
2. On **Version History**, install a version. An uninstalled app cannot call the API.
3. Get the client ID from the app settings and generate a client secret. Benchling shows the secret once. Save it privately in a password manager or the client's secret store, not in a chat.

## Grant project access

A new app cannot see project data until you grant access. In Projects, open the project's **Manage access** or **Manage collaborators**, add the app, choose the narrowest suitable policy and save. Repeat only for projects the app needs. See [Permissions overview](https://help.benchling.com/hc/en-us/articles/9684210957581-Permissions-overview).

| Default policy | Access |
|---|---|
| Read | View project data. Use this for an agent that should not make changes. |
| Append | Create items without editing or archiving existing ones. |
| Write | View, create, edit and archive. Editing notebook entries can be limited to the author's own entries. |
| Admin | Also manage collaborators and project settings. Avoid granting this just to edit entries. |

If editing other authors' entries is necessary, ask an admin about a narrower custom policy with **Edit entries** granted. Team and organization permissions stack with direct grants, and folders inherit the project policy. Check effective access, including any separate inventory, registry or schema permissions.

Keep write-capable credentials out of read-only sessions. For work that needs edits, use a separate least-privileged app in an appropriately restricted client and require approval of `changes_apply`. A successful preview only proves that the app could read the data needed for that plan.

## Configure the client

Use Python 3.11+ and [uv](https://docs.astral.sh/uv/). The client runs `uvx benchling-tools` from [PyPI](https://pypi.org/project/benchling-tools/). To use an unreleased checkout instead, set `args` to `["--from", "/path/to/benchling-tools", "benchling-tools"]`. No separate installation or interactive login is needed.

For clients using `mcpServers`, add this entry to **private user settings**. For another tenant, create a distinct entry with a descriptive label and its own three values. The label selects the process in the client; it is not a tool argument.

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

Use the verified HTTPS tenant origin and the ID and secret of the app installed there. Many clients start subprocesses with a limited environment: configure the server's `env` explicitly rather than assuming a shell setting is inherited.

**Literal configuration values are plaintext.** Prefer client-supported secret injection or secure inputs. If using a file, restrict it to your account and keep it out of shared workspaces, version control, synced settings and logs. Never put a secret in `args`, tool calls or prompts. Restart the server after changes. To rotate a secret, generate a replacement in the Developer Console, update the private configuration and restart. Removing the client entry does not revoke the app; archiving the app revokes API access.

## Check the connection

These are tool names and arguments, not commands. Discovery and the `skill://benchling-tools/SKILL.md` resource work without configuration.

| Tool | Arguments | What it checks |
|---|---|---|
| `auth_status` | `{}` | Local configuration only (`check` defaults to `false`). |
| `auth_status` | `{"check":true}` | Requests an app token when configured. |
| `doctor` | `{}` | Configuration, authentication and read-only API connectivity. |
| `entry_list` | `{"project":"src_example","limit":1}` | Visibility of a specific project; use an ID you know is correct. |

If configuration is incomplete, `auth_status` and `doctor` name the missing variables. Correct them privately. A token rejection calls for checking the tenant, installed app and current credentials. `doctor` reads one page of entries to check that the V3 and V2 entry routes accept the app. An empty page from `entry_list` means the token worked, but it does not prove the app was added to a particular project; check one with `entry_list` filtered by that project, as in the table above. A 403 or 404 on a known object can mean the app is not a collaborator on its project.

## Local state

`BENCHLING_TOOLS_HOME` optionally overrides the platform configuration root for `benchling-tools`. The server derives a stable subdirectory from the normalized tenant URL for plans, journals, locks and upload references. Keep that root private and persistent. Changing the client label or rotating an app secret does not isolate state for the same tenant; use a separate root if isolation is required. Different homes do not share journals or replay protection. See the [threat model](threat-model.md).
