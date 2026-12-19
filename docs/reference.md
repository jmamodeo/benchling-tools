# MCP reference

`benchling-tools` is a stdio MCP server with 46 tools and one read-only skill resource. See [setup and migration](setup.md) for the client configuration and [SKILL.md](../SKILL.md) for example calls to every tool.

## Configuration and discovery

Configure one server per tenant. The client starts `uvx benchling-tools` and supplies `BENCHLING_TENANT_URL`, `BENCHLING_CLIENT_ID` and `BENCHLING_CLIENT_SECRET` through its `env` block. Use private secret injection where possible; literal config values are plaintext. Never pass credentials as tool arguments. Select the server in the client, not in a tool call.

The server starts even when unconfigured. `tools/list` publishes the input and output schemas; `resources/read` on `skill://benchling-tools/SKILL.md` returns the installed agent guide.

| Tool | Arguments and behavior |
|---|---|
| `auth_status` | `{}` checks local configuration (`check: false`). `{"check":true}` checks authentication if configured. |
| `doctor` | `{}` checks configuration, authentication, API connectivity and supported edits. It does not test write access. |

Both identify missing variable names. Restart the process after updating client settings. The server acts as the app, not the browser user. For read-only work, grant only Read in Benchling.

## Calling tools from scripts

Use an MCP client session, initialize it, discover tools, then send `tools/call` with named arguments. For example, to inspect an entry, the request **params** are:

```json
{"name":"entry_inspect","arguments":{"reference":"EXP-0001"}}
```

Use JSON numbers, booleans, arrays and objects, not strings containing serialized JSON. Read the structured [envelope](../schemas/envelope.schema.json): `schema_version` is `"1.0"`, `ok` indicates tool success, `data` holds the result, `error` contains `code`, `message`, `retryable` and `details` on failure, and `meta` holds metadata. Tool-level argument validation errors on registered tools return an `ok: false` `validation_error` envelope (without echoing raw input); MCP protocol errors (`isError: true`) are reserved for unknown tools, transport failures, or unexpected server failures. A successful status or verification call may report a failed task or mismatched records.

For paged lists, supply `next_token` as `cursor` to the same tool with the same filters and ordering. A short or empty page can have a continuation. Most lists take `limit` (50 by default, maximum 100). Offset-based reads use the returned pagination metadata. Check `completeness` (retrieval errors only), `page_complete`, `pagination`, `issues`, `warnings` and any `truncated` or `complete` markers before reporting totals.

## Entries and document parts

`reference` accepts a canonical entry ID (`etr_…`), display ID (`EXP-0001`) or same-tenant URL. `entry_resolve`, `entry_get`, `entry_bulk_get` and `entry_list` include Benchling's `web_url` or `null` if absent.

| Tool | Use |
|---|---|
| `entry_resolve` | Resolve `reference` to a canonical entry. |
| `entry_get` | Read metadata or use `full: true` for content, tables, fields and linked results (`include_results: false` skips linked results). `part_offset`/`part_limit` and `result_offset`/`result_limit` default to 0/100, `table_row_offset`/`table_row_limit` to 0/250. `completeness` reflects retrieval errors only; check `page_complete`, `truncated`, `warnings` and `pagination`. Result fetching stops early once the requested slice is filled (`total: null`, `total_known: false` when more pages remain); use `results_list`, `results_rows` or `export` for full result sets. |
| `entry_bulk_get` | Give either `entry_ids` or `display_ids`, not both. V2 requests are split at 100 IDs. |
| `entry_inspect` | Summarize sections, parts, tables, `text_boxes` and `lookup_tables` without fetching linked results. |
| `entry_list` | Find one page of entries by `project`, `folder`, `schema_id`, exact `name`, `modified_after`, `modified_before`, `creator` or `author`. |
| `entry_fields_get` | Read the schema fields of `reference`. |
| `section_get` | Give `reference` and `section` (title or part ID; use ID for duplicate titles). The part and table-row controls match `entry_get`. |
| `part_get` | Give `reference` and `part_id` for a single part, including text-box detail or lookup-table rows. |
| `table_get` | Give the `docpart_…` `part_id` of an unstructured table. This and `part_get` use `row_offset`/`row_limit` (0/250). |

`entry_list` applies filters on the server. `creator` and `author` take lists of IDs or exact handles (up to 100 each). Each list is any-of, and both filters together must match. `resolved_users` shows the IDs. The creator need not be a current author.

Date bounds are inclusive. A bare `YYYY-MM-DD` is the start or end of that UTC day. Timestamps must include a time zone. `sort` is `created-desc`, `created-asc`, `modified-desc`, `modified-asc`, `name-asc` or `name-desc`. Omission keeps the upstream default. A folder, explicit sort or comma in a name selects V2; other queries use V3. Name matching is exact and case-insensitive except that the V2 single-name filter for commas does not specify case behavior.

`entry_inspect` and `section_get` list fill-in text boxes separately from ordinary headings. A **Comments** heading and its following text paragraphs can appear in `parts` even with empty `text_boxes`. `part_get` returns text, formats, links, mentions and submission status for a text box, or columns and a page of rows under `detail` for a table. Lookup tables are read-only. On a full entry read, `linked_results_unavailable` means `results` could not be assembled; do not treat that as an empty result set.

## Users, folders, templates and schemas

| Tool | Use |
|---|---|
| `users_list` | Search visible users by `handle`, `email`, `id` or `member_of` arrays, or by `name` or `name_includes`. Returns ID, handle, name, email and suspension status. |
| `users_get` | Resolve `user_id_or_handle`. A missing or ambiguous exact handle is an error. |
| `folder_get` | Read one `folder_id`. |
| `template_list` | List templates, optionally by exact `name`. |
| `template_get` | Read `template_id` for note types, sections, results schemas, table names and short text previews. |
| `schema_list` | List `entry`, `entity`, `result` or `run` schemas by optional `kind` and exact, case-sensitive `name`. Omit `kind` for all four. |
| `schema_find` | Find one exact `name`, optionally narrowed by `kind`. Ambiguity reports candidate IDs and kinds. |
| `schema_get` | Read `schema_id` and field definitions including dropdown options, with `field_offset`/`field_limit` (0/250). |

## Containers

- `container_schema_list` returns one page of container schemas with embedded field definitions.
- `container_get` takes `container_id`. With `location: true`, `location_path` runs from well or position through box, plate and parent locations. Check `location_truncated`; traversal stops after ten levels.
- `container_find` accepts one of `barcodes`, exact `name`, `contents` (entity IDs) or `registry_ids`. `in_storage` (location, box or plate ID) can stand alone or narrow any of those except barcodes. Supply `registry` when multiple registries exist.

`barcodes` is an array, one value per item with no commas. One barcode or a name returns a page with `items` and `next_token`. Multiple barcodes are deduplicated and read in groups of 100 across all pages. Check `requested`, `found`, `invalid_barcodes`, `missing_barcodes` and `empty_containers`. An invalid barcode reported by Benchling is not the same as a valid barcode with no match.

Contents, registry and storage searches return `found` and `truncated` (default `limit` 50, maximum 1,000). Registry searches add `registry`, `entities` and `unregistered_ids`. `cursor` applies only to a name or one barcode.

## Insights definitions

These five tools read definitions, never run queries. Access depends on the app and tenant.

| Tool | Use |
|---|---|
| `insights_dashboards_list` | Page through dashboards; optional exact case-insensitive `name` without commas and `creator` list of up to 100 user IDs. |
| `insights_dashboards_get` | Read `dashboard_id`, including `block_count` and `blocks` ordered by index, with unindexed blocks last. |
| `insights_blocks_get` | Read `block_id`, including the definition in `sql_query`. |
| `insights_views_list` | Page through custom view definitions. `exists_in_warehouse` is updated asynchronously. |
| `insights_views_get` | Read `view_id`, including `view_query`. |

## Results and tables

### Record reads and search

- `results_list` reads a V3 page with optional `entry`, `schema_id`, `result_ids`, `page_size` (default and maximum 100) and `cursor`. An entry filter normally returns only accepted results.
- `results_get` reads `result_id` and adds `table_check` for the notebook row. These tools accept V3 `result_…` IDs and V2 assay-result UUIDs. `v2_id` can be `null` if there is no mapping. On lookup failure check `id_namespace` and `lookup`.
- `results_find` takes `schema` (ID or exact name) and optional `where`, `created_after`, `created_before`, `project`, `creator` (array of user IDs or handles), `max_pages` and `cursor`. Use RFC 3339 timestamps. Matches are grouped by entry in `entries`; `pending` is separate because those records have no entry yet. Archived records are skipped.

`results_find` scans up to `max_pages` per source (default 20, range 1–200, 100 records per page), including V2 pending records not seen on V3. On a partial scan, `complete` is false, `truncated` is true and `limit_note` explains the bound. Use the opaque `next_token` to continue. Counts and groups cover the current scan only.

### Table IDs and filtering

`results_tables` takes `reference`, `offset` and `limit` (0/100), optional case-sensitive `name_prefix`, `where` and `counts`. It lists V2 `table_id` values (`strtbl_…`) and their schemas. Counts are on by default: a matching V3 `part_id` (`docpart_…`) supplies `row_count`, `submission_status`, `placeholder_rows` and `used_rows`. Unresolved matches have null counts and `count_note`. `counts: false` skips the normal count lookup.

`results_rows` takes `part_id` (a `docpart_…`, or a `strtbl_…` with `entry`), `limit`, `cursor` and optional `where`. It reads one page of actual table rows, never pending records.

For `results_find`, `results_tables` and `results_rows`, `where` is an array such as `["Run=RUN-01","Status=Reviewed"]`. Every condition must match. Use a display name, system name or field-definition ID. Matching is exact text; links match by ID. This is a local filter:

- `results_tables` reads all rows in each selected table and returns `matching_rows` and `rows_scanned`. A missing column gives `matching_rows: null` and `where_note`. A field absent everywhere is an error.
- `results_rows` filters only the requested page. `scanned` and `matched` are page counts. Continue when `next_token` is present, even with zero matches.

`results_rows` compares submitted cells with the linked result and reports `stale_check`, `warnings` and `stale_cells`. `results_get` reports `table_check.status`: `in_sync`, `stale`, `not_compared`, `no_table_row`, `not_on_entry` or `unavailable`. Archived rows and unsubmitted edits are skipped. After a result update, stale cells need **Re-sync table** in the web app, not acceptance of a pending upload.

### Pending results and verification

`results_pending` reads back `pending`, `accepted` and `archived` states. Use exactly one source:

| Source | Scope |
|---|---|
| `entry` | Applied upload plans for this entry in the server's current tenant store, newest first. Includes possible partial submissions; no `cursor`. |
| `plan_id` | Applied upload plan ID or same-tenant plan file or bundle. Reads IDs from the journal or checks the task once if necessary. |
| `result_ids` | Explicit V2 or V3 IDs, useful for external uploads. |
| `schema_id` and `created_after` | V2 page by schema and time. May include other entries. Continue with `cursor`. |

`counts` covers the records read; `items` is limited (50 by default, maximum 100), pending first. Check `needs_accept`, `not_found_details` and `next_step`. A pending result is not attached to an entry until a person accepts it in Benchling.

`results_list` with `entry` and `results_diff` accept `include_pending: true` for local plan history. On `results_list` the `pending` block is separate and repeated across pages; do not add it once per page. With `include_pending`, `pending_created_after` adds a tenant-wide schema/time window (`sources.schema_window.scope: "tenant_wide_schema"`, `entry_scoped: false`). `pending.counts` separates `this_home` from `schema_window`, and `next_step` counts only entry-scoped `this_home` records while noting any tenant-wide `schema_window` records separately. `source: "this_home"` takes precedence when both sources find a record. `source: "schema_window"` is not proof of a particular entry or table. A diff places such records only on a unique matching table per side; inspect `pending_unplaced` for ambiguous matches.

`results_verify` compares an upload with the records Benchling holds. Provide a `plan_id` or an inline `payload`, never both. For `payload`, use the original [V2 bulk-create body](https://docs.benchling.com/docs/api/v2/benchling-api/assay-results/bulk-create-assay-results) with `assayResults` and optional `tableId`, a result list, or a list of bodies. Provide `result_ids` or `created_after` with optional `created_before`. An optional `entry` excludes other accepted entries, not pending records. A shared schema and wide time range can produce unrelated `extra` rows. The window is limited to 100 pages of 100 per schema; check `source.warnings`.

The report gives counts and samples of `matched`, `mismatched`, `missing` and `extra` rows, plus `needs_accept` and `next_step`. Check the report's own `ok`. `sample` defaults to 20 and allows at most 200 per category. Pairing uses supplied payload IDs first, then exact field matches, then order. Numbers compare by value and string lists without regard to order. Read-back and verification do not mutate the journal.

### Compare runs and save all differences

`results_diff` takes `left` and `right` entry references. Add `:RUN_VALUE` and specify `run_field` to compare runs, including two on one entry. `table` limits exact table names and `fields` limits compared columns; both are arrays. `key` is a field or comma-separated list of fields. Without a key rows pair by position, with a warning.

```json
{
  "name": "results_diff",
  "arguments": {
    "left": "EXP-0001:first",
    "right": "EXP-0001:repeat",
    "run_field": "Run",
    "key": "Well",
    "sample": 10,
    "output": "differences.csv",
    "file_format": "csv"
  }
}
```

- Tables pair by exact name, including trailing numbers. Inspect `tables_not_found`, `tables_only_left`, `tables_only_right`, `duplicate_table_names` and `schema_mismatch`. Duplicate row keys are reported in `duplicate_keys`, not arbitrarily paired.
- Archived and placeholder rows are skipped. `resolve_barcodes` looks up container IDs and uses barcodes for container keys. `compare_blobs` downloads attachments to compare SHA-256 rather than IDs. Both are off by default.
- Counts cover every comparison. `changed` counts changed rows; samples contain changed fields and `only_left`/`only_right` rows (default 20, maximum 200 per category). Pending comparisons also report `pending_left` and `pending_right`.
- Omit both `output` and `file_format` for the summary alone. Supply both to write the **full** JSON or CSV file (`file_format: "json"` or `"csv"`), one row per changed field or unpaired row. The response keeps the counts and bounded samples and adds `output` with `path`, `format`, `row_count`, `checksum` (SHA-256) and `checksum_algorithm`. `overwrite` defaults to `false`. The tool can write locally but never changes Benchling.

## Files and audit history

Paths refer to the server machine, not the chat UI. Use approved private destinations. `export` and `audit_export` take `format` (`json` or `csv`), not the `file_format` used by `results_diff`. They page through reads internally and leave existing files unchanged unless `overwrite` is true.

### Export

`export` requires `kind`, `output` and `format`. It returns `row_count`, `columns`, `path` and a SHA-256 `checksum`, not the rows.

| `kind` | Selection |
|---|---|
| `table` | Unstructured table `part_id` (`docpart_…`). |
| `results-table` | Results `part_id` (`docpart_…` or `strtbl_…` with `entry`). If no corresponding part is found for a listed table, export falls back to the entry's assay results for that schema. |
| `results-table` across entries | Choose `entries` (array of references), `folder`, or `project` with `modified_after`, `modified_before` or both. Folder dates are optional. Do not combine with `part_id`, `entry` or `schema_id`. |
| `assay-results` | Optional `entry` and `schema_id` filters. Columns include scalar metadata and one display-name column per field. |

Multi-entry dates filter entry modification times, not result creation times. Folder and project selections read every entry page. Each entry is exported once. Rows start with `entry_id`, `table_name` and `table_id`; colliding columns get a `__table` suffix and extra underscores as needed. Other columns follow first-seen order. `source` records the selection and table counts; the summary adds `entry_count` and `table_count`. An unreadable entry or table aborts the export.

Cells use the evaluated value when present, otherwise the input. Links become IDs, empty fields are `null` in JSON and blank in CSV, and multi-value CSV fields contain JSON arrays.

### Audit and attachments

- `audit_list` reads a page of audit events. Filter by `object` (array of up to ten IDs, entry display IDs or same-tenant URLs), `action`, `user`, `reason_code` (arrays), `created_after` and `created_before`. Dates follow entry-list rules. `sort` defaults to `created-asc` or use `created-desc`. `summary` counts users, clients, actions and item types on that page.
- `audit_get` reads one `audit_log_id`. These beta routes depend on app permissions; a 403 is `access_denied`.
- `audit_export` takes one `object` string and `output`, with the same filters and sort. `format` defaults to `csv`. It returns `event_count`, file information, `source` and `summary`. If more than `max_events` match (default 10,000, maximum 1,000,000), no file is written.
- `blob_get` reads metadata by `blob_id` (V2 UUID or `attachment_…`). `blob_download` takes `blob_id` and `output`; use `expect_size`, `expect_sha256`, `expect_md5` or `compare` with a reference file. Without expectations, `verified` is false. A failed check leaves the destination unchanged. `force: true` allows replacement.

## Preview and apply changes

`changes_plan` takes `family`, an inline `spec` object and, for changes to existing entries, `entry`. It validates the [change specification](../schemas/change-spec.schema.json), reads Benchling and saves an immutable local preview. Review the target, before/after diff, warnings and files with the person before calling `changes_apply`.

| Family | Specification |
|---|---|
| `entry` | `entry_template_id`, `folder_id`, `name` and optional `schema_fields`. Omit `entry`. Preview checks that the template and folder are active. Creation returns the new entry ID and `web_url`. |
| `document` | `insert` with `parts` and `position`; `delete` with `from_part_id`; `move` with `from_part_id` and `position`; `replace_text` with `part_id` and `text`. Positions are `beginning_of_document`, `end_of_document` or a part ID to insert before. A move must leave a section first. |
| `table` | `set_cells` with `table_part_id` and `updates` of zero-based `row`, `column`, `value`; or `append_rows` with `table_part_id` and `rows`. Only unstructured tables are editable. |
| `fields` | `schema_fields` keyed by V3 system name or field-definition ID, each wrapping a `value`. Entry fields do not accept display names. |
| `results` | Create by `table_id` and `assay_results` or a `batches` array, or update accepted results from CSV. See below. |
| `containers` | Omit `entry`. `create` takes `schema_id` and container properties. `transfer` takes `source_container_id`, `destination_container_id` and `destination_contents` with `entity_id`. Apply rechecks the schema or both containers' modification timestamps. |

### Results need a table first

The results table must exist in the entry before results can be written to it ([Uploading Results](https://docs.benchling.com/docs/example-creating-results)). Check with `results_tables`. If the schema has no table, preview a document plan to [insert one](https://docs.benchling.com/docs/creating-a-new-notebook-entry-containing-results). It is a separate write requiring separate approval. Read `results_tables` again for the new `table_id`, then plan the results.

```json
{
  "name": "changes_plan",
  "arguments": {
    "entry": "etr_example",
    "family": "document",
    "spec": {
      "operation": "insert",
      "position": "end_of_document",
      "parts": [{"contentType":"results_table","name":"Measurements","resultSchemaId":"assaysch_example"}]
    }
  }
}
```

`results_table_missing` includes a suggested `document_spec` and `next_step`; nothing is staged or saved. If the schema has a table but the specified ID is not on the entry, check `result_table_not_on_entry` and use the correct table.

`results_capacity` takes `reference` and, optionally, either a `plan_id` or an inline upload `spec` to count planned rows. A single empty `UNSUBMITTED` placeholder uses zero rows. The report includes `used_rows`, `pending_known`, `planned`, `remaining_without_pending`, `remaining_with_pending` and `fits`:

- `true` or `false` when the answer is independent of known pending rows;
- `unknown_pending` when the upload fits only without pending rows;
- `unknown` when no single matching V3 part is found.

`include_schema_pending: true` with `created_after` adds tenant-wide informational counts across the schema (`pending_schema` with `pending_schema_scope: "tenant_wide"`), not entry-scoped and not used for `fits`. The tool reports capacity without saving a plan. `changes_plan` refuses known overflow with `table_capacity_exceeded` before staging files. Benchling's table limit is 1,000 rows. The toolkit caps each batch at 500 records, distinct from the bulk-create API's 4,000-record limit.

### Upload, update and attach

Example inline result upload `spec` for two tables:

```json
{
  "batches": [
    {"table_id":"strtbl_example","assay_results":[{"schemaId":"assaysch_example","fields":{"note":{"value":"First"}}}]},
    {"table_id":"strtbl_other","assay_results":[{"schemaId":"assaysch_other","fields":{"note":{"value":"Second"}}}]}
  ]
}
```

See [examples](../examples/) for synthetic single-table, multi-schema, invalid and table-edit specs. Pass the object, not its filename. Upload fields accept system names, field-definition IDs or display names. Preview resolves them to system names in `field_name_map`; ambiguous fields report candidates. Use dropdown option IDs, not labels. Link checks reject missing or archived targets and incompatible schemas.

A missing `projectId` defaults to the entry's project or its folder's project. Inspect `after.project_defaults`. If neither is readable, supply a project ID; explicit `null` requests creator-only access, which some tenants reject. Do not supply result IDs for new rows.

For CSV updates, supply `csv_path`, `id_column` and `column_map` **instead of** `spec`:

```json
{"name":"changes_plan","arguments":{"family":"results","entry":"etr_example","csv_path":"updates.csv","id_column":"id","column_map":["Note=note"]}}
```

Use V3 result IDs and explicit `CSV_COLUMN=FIELD` mappings (display name, system name or field ID). The alternative inline `spec` has `operation: "update"` and `column_map` as a mapping object. At most 500 rows are accepted. Blank cells clear populated values; unmapped or unchanged values are not written. Apply uses frozen changes, not a second read of the CSV.

Attachment fields take existing blob IDs or `{"file":"plots/example.png"}` with optional `blob_type` (`RAW_FILE` or `VISUALIZATION`) and `mime_type`. Relative paths use the server working directory; `file:PATH` in a CSV uses its folder. Preview reports the base name, size, SHA-256 and MD5 under `after.uploads`. Empty files, files inside toolkit state, files above 100 MiB and totals above 1 GiB are refused. Apply checks all batches and rechecks files before upload. If linking fails, inspect `orphaned_blob_ids`: blobs can remain unlinked and a new plan can upload them again.

### Apply, track and reconcile

- `changes_apply` takes only `plan_id`. Use the ID of the approved local preview on the same tenant. A successful submission is not a successful task: each result table has a separate task, and a failed batch need not stop later batches.
- `changes_status` takes exactly one of `plan_id` or `task_id`. By default it checks each task once. `wait: true` polls with backoff up to `timeout` seconds (default 300). It records task information in local upload journals. An independent task lookup does not need a plan and saves nothing. An unknown or expired task is not evidence that nothing was written.
- `changes_export` takes a local `plan_id` and `output`. It writes a portable JSON bundle with plan, checksum and journal. Existing files require `force: true`. Treat exported data as sensitive even though the bundle contains no credentials.

`changes_status`, `results_pending` and `results_verify` can read a same-tenant bundle as `plan_id` in a different home. A plain plan file needs its applied journal beside it as `<plan-id>.journal.json` for read-back. Portable files are not inputs to `changes_apply`.

For uploads, `submission_pending` means the request was submitted; task success means `pending_integration`. A valid error `index` maps to a zero-based batch row and local correlation ID. Check `unmatched_row_errors` for other errors. Relay `next_step` and the entry `web_url` to the person: review counts before accepting in Benchling, as acceptance can include other pending records of that schema. Confirm with `results_pending` and `results_verify`.

## Safety model

Plan files and journals start fresh per normalized tenant URL under the application home (`BENCHLING_TOOLS_HOME` overrides the default). [Reconcile older uploads before switching](setup.md#upgrading). Apply checks the checksum, tenant and journal under a per-plan lock. Once attempted, a plan is spent, even on failure. The checksum detects corruption; it is not a signature.

Document and table changes use entry versions. Field and result updates rely on local pre-write comparisons and are not atomic. A stale read requires a new preview. A text replacement, multi-row update or multi-table upload can partially complete. Writes are never automatically retried. For `applying`, `partial` or `unknown`, reconcile the journal and actual remote records before considering another plan.

See [architecture](../ARCHITECTURE.md), [API limitations](api-limitations.md), [research notes](research.md) and the [threat model](threat-model.md).
