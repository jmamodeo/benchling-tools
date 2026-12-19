"""Typed MCP tools. The server binds a single runtime and wraps results in an envelope."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, WithJsonSchema

from . import audit, capacity, insights, listing
from .blob_download import download_blob
from .change_spec import CHANGE_SPECIFICATION_SCHEMA, parse_change_specification
from .errors import AuthenticationError, ValidationError
from .export import export_dataset, export_entries, multi_entry_requested
from .models import PlanFamily
from .results_diff import diff_results
from .results_find import DEFAULT_MAX_PAGES, MAX_PAGES_LIMIT, find_results
from .row_filter import count_tables, filter_page, parse_where
from .runtime import Runtime
from .services import part_content
from .stale import annotate_rows, check_result_tables

Handler = Callable[..., Awaitable[Any]]
WriteClass = Literal["read", "local", "benchling"]
TOOLS: list[tuple[Handler, WriteClass]] = []


def tool(writes: WriteClass) -> Callable[[Handler], Handler]:
    def register(handler: Handler) -> Handler:
        TOOLS.append((handler, writes))
        return handler

    return register


def _integer(value: Any) -> Any:
    """Accept integer strings without coercing booleans or floats."""
    if isinstance(value, bool | float):
        raise ValueError("must be an integer, not a boolean or a float")
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            raise ValueError("must be an integer") from None
    return value


Integer = Annotated[int, BeforeValidator(_integer), WithJsonSchema({"type": "integer"})]
Specification = Annotated[Any, WithJsonSchema(CHANGE_SPECIFICATION_SCHEMA)]
Payload = Annotated[Any, WithJsonSchema({"type": ["object", "array"]})]
EntryReference = Annotated[
    str, Field(description="Entry ID (etr_…), display ID, or same-tenant entry URL.")
]
Cursor = Annotated[
    str | None,
    Field(description="next_token from the previous page. Omit it to read the first page."),
]
_PAGE_SIZE = Field(
    description="Page size, from 1 to 100.", json_schema_extra={"minimum": 1, "maximum": 100}
)
PageSize = Annotated[int, _PAGE_SIZE]
StrictPageSize = Annotated[Integer, _PAGE_SIZE]


@tool("read")
async def auth_status(
    runtime: Runtime,
    *,
    check: Annotated[
        bool,
        Field(
            description="Request an access token to check the credentials. The token is never returned."
        ),
    ] = False,
) -> dict[str, Any]:
    """Report missing MCP client variables. Set check to verify authentication."""
    if runtime.missing:
        return {"configured": False, "missing": runtime.missing}
    auth = runtime.api.auth
    if check:
        await asyncio.to_thread(auth.headers, runtime.environment)
    status = auth.status(runtime.environment)
    if check:
        status["token_check"] = {"ok": True}
    return status


def _doctor_failure_message(result: dict[str, Any]) -> str:
    failed = [check for check in result.get("checks", []) if not check.get("ok")]
    if not failed:
        return "Doctor checks failed"
    summary = str(failed[0].get("error") or "Doctor checks failed")
    hint = str(failed[0].get("hint") or "")
    if hint and hint not in summary:
        return f"{summary}. {hint}"
    return summary


@tool("read")
async def doctor(runtime: Runtime) -> Any:
    """Check configuration, authentication, API connectivity, and supported edit types.

    A failed check is an authentication_error whose details hold every check.
    """
    result = await runtime.service.doctor()
    if isinstance(result, dict) and result.get("ok") is False:
        raise AuthenticationError(_doctor_failure_message(result), details=result)
    return result


def _pagination(offset: int, returned: int, total: int) -> dict[str, Any]:
    end = offset + returned
    return {
        "offset": offset,
        "returned": returned,
        "total": total,
        "next_offset": end if end < total else None,
    }


def _page_table(table: dict[str, Any], row_offset: int, row_limit: int) -> dict[str, Any]:
    content = part_content(table)
    rows = content.get("rows", [])
    page = rows[row_offset : row_offset + row_limit]
    content["rows"] = page
    table["pagination"] = _pagination(row_offset, len(page), len(rows))
    return table


@tool("read")
async def entry_resolve(
    runtime: Runtime,
    *,
    reference: EntryReference,
) -> Any:
    """Resolve an entry ID, display ID, or same-tenant URL to its canonical entry.

    web_url is the entry's link in the Benchling web app, or null when Benchling
    returns none.
    """
    return await runtime.service.resolve_entry(reference)


@tool("read")
async def entry_get(
    runtime: Runtime,
    *,
    reference: EntryReference,
    full: Annotated[
        bool,
        Field(
            description="Return a paged snapshot of parts, tables, and results. Without it, return entry metadata only."
        ),
    ] = False,
    part_offset: Annotated[
        int,
        Field(
            description="Document parts to skip with full. Zero is the first.",
            json_schema_extra={"minimum": 0},
        ),
    ] = 0,
    part_limit: Annotated[
        int,
        Field(
            description="Most document parts to return with full.", json_schema_extra={"minimum": 1}
        ),
    ] = 100,
    result_offset: Annotated[
        int,
        Field(
            description="Result records to skip with full. Zero is the first.",
            json_schema_extra={"minimum": 0},
        ),
    ] = 0,
    result_limit: Annotated[
        int,
        Field(
            description="Most result records to return with full.", json_schema_extra={"minimum": 1}
        ),
    ] = 100,
    table_row_offset: Annotated[
        int,
        Field(
            description="Rows to skip in each table on the page.", json_schema_extra={"minimum": 0}
        ),
    ] = 0,
    table_row_limit: Annotated[
        int,
        Field(
            description="Most rows to return from each table on the page.",
            json_schema_extra={"minimum": 1},
        ),
    ] = 250,
    include_results: Annotated[
        bool,
        Field(
            description=(
                "Include linked results with full. Set false to skip the linked-results walk."
            )
        ),
    ] = True,
) -> Any:
    """Fetch entry metadata, or with full a paged snapshot of its structured content.

    web_url is the entry's link in the Benchling web app (V3 webUrl), or null.
    With full, completeness indicates only whether retrieval had no errors; check
    page_complete, truncated, warnings, and pagination to see whether parts, tables,
    or linked results were paged. Linked-result fetching stops early once
    result_offset + result_limit records are read (reporting total null and
    total_known false when more pages remain). For full result sets or large entries,
    use include_results false or call results_list, results_rows, or export.
    """
    data = await runtime.service.get_entry(
        reference,
        full=full,
        include_results=include_results,
        max_results=(result_offset + result_limit) if (full and include_results) else None,
    )
    if not full:
        return data
    all_parts = data["parts"]
    all_results = data["results"]
    parts = all_parts[part_offset : part_offset + part_limit]
    results = all_results[result_offset : result_offset + result_limit]
    part_ids = {part.get("id") for part in parts}
    data["parts"] = parts
    data["tables"] = {
        key: _page_table(value, table_row_offset, table_row_limit)
        for key, value in data["tables"].items()
        if key in part_ids
    }
    data["results"] = results
    parts_page = _pagination(part_offset, len(parts), len(all_parts))
    if not include_results:
        results_page: dict[str, Any] = {
            "offset": result_offset,
            "returned": 0,
            "total": None,
            "total_known": False,
            "next_offset": None,
            "skipped": True,
        }
        results_truncated = False
    else:
        has_more_results = bool(data.get("result_retrieval", {}).get("has_more"))
        if has_more_results:
            results_page = {
                "offset": result_offset,
                "returned": len(results),
                "total": None,
                "total_known": False,
                "next_offset": result_offset + len(results),
            }
            results_truncated = True
        else:
            results_page = {
                **_pagination(result_offset, len(results), len(all_results)),
                "total_known": True,
            }
            results_truncated = results_page["next_offset"] is not None
    parts_truncated = parts_page["next_offset"] is not None
    truncated_tables = [
        part_id
        for part_id, table in data["tables"].items()
        if table.get("pagination", {}).get("next_offset") is not None
    ]
    warnings: list[str] = []
    if parts_truncated:
        warnings.append(
            f"Returned {len(parts)} of {len(all_parts)} parts; "
            f"page with part_offset={parts_page['next_offset']}."
        )
    if results_truncated:
        if results_page["total_known"]:
            warnings.append(
                f"Returned {len(results)} of {results_page['total']} results; "
                f"page with result_offset={results_page['next_offset']} or use "
                "results_list/export."
            )
        else:
            warnings.append(
                f"Returned {len(results)} results (more pages exist; stopped early); "
                f"page with result_offset={results_page['next_offset']} or use "
                "results_list/export."
            )
    if truncated_tables:
        warnings.append(
            f"Truncated table rows for {len(truncated_tables)} table(s) "
            f"({', '.join(truncated_tables)}); page with table_row_offset or use "
            "table_get/results_rows/export."
        )
    data["pagination"] = {
        "parts": parts_page,
        "results": results_page,
        "table_rows": {"offset": table_row_offset, "limit_per_table": table_row_limit},
    }
    data["page_complete"] = not (parts_truncated or results_truncated or bool(truncated_tables))
    data["truncated"] = {
        "parts": parts_truncated,
        "results": results_truncated,
        "table_rows": truncated_tables,
    }
    data["warnings"] = warnings
    return data


@tool("read")
async def entry_bulk_get(
    runtime: Runtime,
    *,
    entry_ids: Annotated[
        list[str] | None,
        Field(
            description="Entry ID (etr_…). Repeat for several. Use this or display_ids, not both."
        ),
    ] = None,
    display_ids: Annotated[
        list[str] | None,
        Field(description="Entry display ID. Repeat for several. Use this or entry_ids, not both."),
    ] = None,
) -> Any:
    """Fetch entries by ID or display ID, chunking requests at 100 identifiers.

    Each item adds web_url, the entry's Benchling web-app link (V2 webURL), or null.
    """
    return await runtime.service.get_entries(entry_ids=entry_ids, display_ids=display_ids)


@tool("read")
async def entry_inspect(
    runtime: Runtime,
    *,
    reference: EntryReference,
) -> Any:
    """Summarize an entry's sections, part IDs, schemas, and tables without full content.

    Part IDs are v3_document_part ids (docpart_…), the ids section_get, part_get,
    table_get, and results_rows take. They are not the v2_structured_table ids
    (strtbl_…) that results_tables returns. text_boxes lists each fill-in text box
    (part_id, name, full text, submission_status, is_submittable, section).
    lookup_tables lists each lookup table (part_id, name, row_count).
    text_boxes holds only DocumentPartTextBox parts. A labeled area such as
    Comments may instead be a DocumentPartHeader followed by DocumentPartText
    paragraphs; read those with section_get or part_get.
    """
    return await runtime.service.inspect_entry(reference)


@tool("read")
async def template_get(
    runtime: Runtime,
    *,
    template_id: Annotated[str, Field(description="Entry template ID (tmpl_…).")],
) -> Any:
    """Get an entry template and summarize its structure (from V2; V3 has metadata only)."""
    return await runtime.service.get_template(template_id)


@tool("read")
async def template_list(
    runtime: Runtime,
    *,
    name: Annotated[str | None, Field(description="Exact entry-template name.")] = None,
    limit: PageSize = 50,
    cursor: Cursor = None,
) -> Any:
    """List one page of entry templates. Pass next_token as cursor to continue."""
    return await runtime.service.list_templates(name=name, limit=limit, cursor=cursor)


@tool("read")
async def folder_get(
    runtime: Runtime,
    *,
    folder_id: Annotated[str, Field(description="Folder ID (lib_…).")],
) -> Any:
    """Get a folder by folder ID (lib_…)."""
    return await runtime.service.get_folder(folder_id)


@tool("read")
async def users_list(
    runtime: Runtime,
    *,
    handle: Annotated[list[str] | None, Field(description="Exact handle; repeatable.")] = None,
    email: Annotated[
        list[str] | None, Field(description="Exact email; repeatable, max 100.")
    ] = None,
    name: Annotated[str | None, Field(description="Exact user name.")] = None,
    name_includes: Annotated[str | None, Field(description="User name substring.")] = None,
    id: Annotated[list[str] | None, Field(description="User ID (ent_…); repeatable.")] = None,
    member_of: Annotated[
        list[str] | None, Field(description="Organization ID; repeatable.")
    ] = None,
    limit: PageSize = 50,
    cursor: Cursor = None,
) -> Any:
    """List one page of visible users using V2 server-side filters."""
    return await listing.list_users(
        runtime.api,
        handles=handle,
        emails=email,
        name=name,
        name_includes=name_includes,
        ids=id,
        member_of=member_of,
        limit=limit,
        cursor=cursor,
    )


@tool("read")
async def users_get(
    runtime: Runtime,
    *,
    user_id_or_handle: Annotated[str, Field(description="User ID (ent_…) or exact handle.")],
) -> Any:
    """Get one visible user by ID or exact handle."""
    return await listing.get_user(runtime.api, user_id_or_handle)


@tool("read")
async def entry_list(
    runtime: Runtime,
    *,
    project: Annotated[
        str | None,
        Field(description="Project ID (src_…). Omit to list entries from every readable project."),
    ] = None,
    folder: Annotated[
        str | None,
        Field(description="Folder ID (lib_…). Uses V2 because V3 entry listing ignores folder."),
    ] = None,
    schema_id: Annotated[
        str | None, Field(description="Entry schema ID. Omit to include every schema.")
    ] = None,
    name: Annotated[
        str | None,
        Field(
            description="Exact entry name, not a substring. A comma in the name uses the V2 name parameter."
        ),
    ] = None,
    modified_after: Annotated[
        str | None,
        Field(
            description=(
                "Inclusive lower bound. A bare YYYY-MM-DD is the start of that UTC day; a timestamp must "
                "include a time zone."
            )
        ),
    ] = None,
    modified_before: Annotated[
        str | None,
        Field(
            description=(
                "Inclusive upper bound. A bare YYYY-MM-DD is the end of that UTC day; a timestamp must "
                "include a time zone."
            )
        ),
    ] = None,
    creator: Annotated[
        list[str] | None, Field(description="Creator user ID (ent_…) or exact handle; repeatable.")
    ] = None,
    author: Annotated[
        list[str] | None, Field(description="Author user ID (ent_…) or exact handle; repeatable.")
    ] = None,
    sort: Annotated[
        listing.EntrySort | None,
        Field(
            description=(
                "Order: created-desc (newest first), created-asc, modified-desc, modified-asc, name-asc, "
                "or name-desc. The query then uses V2. Omit for Benchling's default, most recently "
                "modified first. A next_token from one sort must not be reused with another."
            )
        ),
    ] = None,
    limit: PageSize = 50,
    cursor: Cursor = None,
) -> Any:
    """List one page of entries. folder or sort uses V2; the server applies every filter.

    Each row includes web_url, the entry's Benchling web-app link, or null if none.
    The reply's sort is the applied V2 order, such as createdAt:desc, or null.
    """
    return await runtime.service.list_entries(
        project=project,
        folder=folder,
        schema_id=schema_id,
        name=name,
        modified_after=modified_after,
        modified_before=modified_before,
        creator=creator,
        author=author,
        sort=sort,
        limit=limit,
        cursor=cursor,
    )


@tool("read")
async def entry_fields_get(
    runtime: Runtime,
    *,
    reference: EntryReference,
) -> Any:
    """Get the schema field values of an entry, by system name."""
    return await runtime.service.get_entry_fields(reference)


@tool("read")
async def section_get(
    runtime: Runtime,
    *,
    reference: EntryReference,
    section: Annotated[
        str,
        Field(
            description="Section part id (docpart_…) from entry_inspect, or a unique section title."
        ),
    ],
    part_offset: Annotated[
        int,
        Field(
            description="Parts in the section to skip. Zero is the first.",
            json_schema_extra={"minimum": 0},
        ),
    ] = 0,
    part_limit: Annotated[
        int,
        Field(description="Most parts in the section to return.", json_schema_extra={"minimum": 1}),
    ] = 100,
    table_row_offset: Annotated[
        int,
        Field(
            description="Rows to skip in each table in the section.",
            json_schema_extra={"minimum": 0},
        ),
    ] = 0,
    table_row_limit: Annotated[
        int,
        Field(
            description="Most rows to return from each table in the section.",
            json_schema_extra={"minimum": 1},
        ),
    ] = 250,
) -> Any:
    """Get one section of an entry by stable part ID or a unique section title, paged.

    text_boxes and lookup_tables summarize the text boxes and lookup tables among
    the returned parts, as in entry_inspect. A labeled area built from a header
    and text paragraphs, rather than a text box, comes back as those parts, in
    document order, with empty paragraphs kept.
    """
    data = await runtime.service.get_section(reference, section)
    parts = data["parts"]
    page = parts[part_offset : part_offset + part_limit]
    part_ids = {part.get("id") for part in page}
    data["parts"] = page
    data["tables"] = {
        key: _page_table(value, table_row_offset, table_row_limit)
        for key, value in data["tables"].items()
        if key in part_ids
    }
    for key in ("text_boxes", "lookup_tables"):
        data[key] = [item for item in data[key] if item.get("part_id") in part_ids]
    data["pagination"] = {
        "parts": _pagination(part_offset, len(page), len(parts)),
        "table_rows": {"offset": table_row_offset, "limit_per_table": table_row_limit},
    }
    return data


@tool("read")
async def part_get(
    runtime: Runtime,
    *,
    reference: EntryReference,
    part_id: Annotated[
        str, Field(description="v3_document_part id (docpart_…), as listed by entry_inspect.")
    ],
    row_offset: Annotated[
        int,
        Field(
            description="Table rows to skip when the part is a table.",
            json_schema_extra={"minimum": 0},
        ),
    ] = 0,
    row_limit: Annotated[
        int,
        Field(
            description="Most table rows to return when the part is a table.",
            json_schema_extra={"minimum": 1},
        ),
    ] = 250,
) -> Any:
    """Get one document part of an entry by part ID, with its available detail.

    Reads only that part (parts/items with id.anyOf), not a full entry snapshot,
    and falls back to the snapshot if Benchling rejects the filter. For an
    unstructured, results, or lookup table, detail holds its columns and a page of
    rows. A text box adds text_box: name, text, formats, links, mentions,
    submission_status, and is_submittable.
    """
    data = await runtime.service.get_part(reference, part_id)
    if data.get("detail"):
        data["detail"] = _page_table(data["detail"], row_offset, row_limit)
    return data


@tool("read")
async def table_get(
    runtime: Runtime,
    *,
    part_id: Annotated[
        str,
        Field(
            description=(
                "v3_document_part id (docpart_…) of an unstructured table, from entry_inspect. Not a "
                "strtbl_ id."
            )
        ),
    ],
    row_offset: Annotated[
        int,
        Field(
            description="Table rows to skip. Zero is the first row.",
            json_schema_extra={"minimum": 0},
        ),
    ] = 0,
    row_limit: Annotated[
        int, Field(description="Most table rows to return.", json_schema_extra={"minimum": 1})
    ] = 250,
) -> Any:
    """Get a page of an unstructured table by its v3_document_part id (docpart_…)."""
    table = await runtime.service.get_table(part_id)
    return _page_table(table, row_offset, row_limit)


@tool("read")
async def schema_get(
    runtime: Runtime,
    *,
    schema_id: Annotated[
        str,
        Field(
            description=(
                "Schema ID. es_… is read as an entity schema, assaysch_… as a result schema, runsch_… as "
                "a run schema, and any other id as an entry schema."
            )
        ),
    ],
    field_offset: Annotated[
        int,
        Field(
            description="Field definitions to skip. Zero is the first.",
            json_schema_extra={"minimum": 0},
        ),
    ] = 0,
    field_limit: Annotated[
        int,
        Field(description="Most field definitions to return.", json_schema_extra={"minimum": 1}),
    ] = 250,
) -> Any:
    """Get an entry, entity, result, or run schema and a page of its field definitions.

    Dropdown fields include the dropdown and its options.
    """
    data = await runtime.service.get_schema(schema_id)
    fields = data["field_definitions"]
    page = fields[field_offset : field_offset + field_limit]
    data["field_definitions"] = page
    data["pagination"] = _pagination(field_offset, len(page), len(fields))
    return data


@tool("read")
async def schema_find(
    runtime: Runtime,
    *,
    name: Annotated[str, Field(description="Exact, case-sensitive schema name.")],
    kind: Annotated[
        str | None, Field(description="entry, entity, result, or run. Omit to search all kinds.")
    ] = None,
) -> Any:
    """Find one schema by exact name and return its field definitions and options."""
    return await runtime.service.find_schema(name, kind=kind)


@tool("read")
async def schema_list(
    runtime: Runtime,
    *,
    kind: Annotated[
        str | None,
        Field(description="entry, entity, result, or run. Omit to list all four, in that order."),
    ] = None,
    name: Annotated[str | None, Field(description="Exact, case-sensitive schema name.")] = None,
    limit: PageSize = 50,
    cursor: Cursor = None,
) -> Any:
    """List entry, entity, result, or run schemas. Follow next_token to see the rest."""
    return await runtime.service.list_schemas(kind=kind, name=name, limit=limit, cursor=cursor)


@tool("read")
async def container_get(
    runtime: Runtime,
    *,
    container_id: Annotated[str, Field(description="Inventory container ID (con_…).")],
    location: Annotated[
        bool,
        Field(description="Also follow parentStorageId up to the top and return location_path."),
    ] = False,
) -> Any:
    """Get an inventory container by container ID (con_…).

    location adds location_path, from the container's parent up to the top.
    Each item has id, kind (well, position, plate, box or location), name,
    barcode and schema_id. A parentStorageId of loc_…, box_… or plt_… is read
    with V2 Get location, Get box or Get plate, one read per level; a
    coordinate such as plt_…:A1 adds the well (or box position) before its
    plate or box. An unknown ID prefix ends the path with kind null. Reading
    stops after 10 levels, a guard against cycles, and location_truncated is
    then true.
    """
    return await runtime.service.get_container(container_id, location=location)


@tool("read")
async def container_find(
    runtime: Runtime,
    *,
    barcodes: Annotated[
        list[str] | None,
        Field(
            description=(
                "Exact container barcodes, one per item (no commas). "
                "Duplicates are dropped and order is kept."
            )
        ),
    ] = None,
    name: Annotated[str | None, Field(description="Exact container name.")] = None,
    contents: Annotated[
        list[str] | None,
        Field(
            description=(
                "Entity IDs a container holds (sent as storageContentsIds), one per item (no commas)."
            )
        ),
    ] = None,
    registry_ids: Annotated[
        list[str] | None,
        Field(description=("Entity registry IDs, resolved in registry, one per item (no commas).")),
    ] = None,
    registry: Annotated[
        str | None,
        Field(
            description="Registry ID (src_…) for registry_ids. Omit when the tenant has one registry."
        ),
    ] = None,
    in_storage: Annotated[
        str | None,
        Field(
            description="Location, box or plate ID (loc_…, box_…, plt_…); sent as ancestorStorageId."
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(
            description=(
                "Page size, from 1 to 100, for name or one barcode. With contents, registry_ids or "
                "in_storage: most containers to return, from 1 to 1000."
            ),
            json_schema_extra={"minimum": 1, "maximum": 1000},
        ),
    ] = 50,
    cursor: Annotated[
        str | None,
        Field(
            description=(
                "next_token from the previous page. Omit it to read the first page. Only for name or one "
                "barcode."
            )
        ),
    ] = None,
) -> Any:
    """Find containers by barcode (repeatable), name, contents, registry ID or storage.

    Give exactly one of barcodes, name, contents or registry_ids, or in_storage
    on its own. in_storage combines with name, contents and registry_ids.

    One barcode, or a name, returns one page as items and next_token. Several
    barcodes return requested, found, invalid_barcodes,
    missing_barcodes (valid, but no container matched) and empty_containers
    (found with no contents). Each found item has barcode, container_id,
    schema_id, archived, parent_storage_id, and contents with entity_id,
    entity_registry_id and batch_id. The barcodes are sent to V2 GET
    /containers 100 per request and every page is read, so limit and
    cursor do not apply. Benchling answers an invalid barcode with a 400 that
    lists invalidBarcodes ("returns a 400 error that includes a list of which
    barcodes are invalid", Benchling docs, List containers). Those barcodes are
    reported, not failed, and the rest of that chunk is read again once. One
    barcode follows the same rule: its page adds invalid_barcodes, and an
    invalid barcode gives items [] with a hint. Only bad input (an
    empty value, a comma inside one value) is a validation_error.

    contents, registry_ids and in_storage return found (the same items) and
    truncated, reading every page up to limit containers (default 50, at
    most 1000). Entity IDs are sent as storageContentsIds ("Restricts results
    to those that hold containers with at least one of the specified
    entities", List containers) 100 per request, and in_storage as
    ancestorStorageId ("Restricts results to those located in the specified
    inventory"). registry_ids values are resolved with V2 Bulk get registered
    entities in registry, or in the tenant's only registry from V2 List
    registries; with several, the error lists their id and name. The reply
    adds registry, entities (registry_id, entity_id, name, schema_id) and
    unregistered_ids (IDs the registry did not return).

    barcodes, contents and registry_ids are lists; one barcode keeps the
    one-page reply.
    """
    return await runtime.service.find_containers(
        barcode=barcodes or None,
        name=name,
        contents=contents or None,
        registry_ids=registry_ids or None,
        registry=registry,
        in_storage=in_storage,
        limit=limit,
        cursor=cursor,
    )


@tool("read")
async def container_schema_list(
    runtime: Runtime,
    *,
    limit: PageSize = 50,
    cursor: Cursor = None,
) -> Any:
    """List one page of container schemas and their field definitions."""
    return await runtime.service.list_container_schemas(limit=limit, cursor=cursor)


@tool("read")
async def results_list(
    runtime: Runtime,
    *,
    entry: Annotated[
        str | None,
        Field(
            description="Entry ID (etr_…), display ID, or URL. Omit to list results from every entry."
        ),
    ] = None,
    schema_id: Annotated[
        str | None,
        Field(description="Result schema ID (assaysch_…). Omit to include every result schema."),
    ] = None,
    result_ids: Annotated[
        list[str] | None,
        Field(
            description=(
                "Result id to list: a V3 result id (result_…) or a V2 assay result UUID. Repeat for "
                "several, up to 100."
            )
        ),
    ] = None,
    page_size: Annotated[
        int,
        Field(
            description="Result records per page, from 1 to 100.",
            json_schema_extra={"minimum": 1, "maximum": 100},
        ),
    ] = 100,
    cursor: Cursor = None,
    include_pending: Annotated[
        bool,
        Field(
            description=(
                "With entry: add a pending block with the still-pending results of this home's applied "
                "upload plans for the entry, which entry filters miss."
            )
        ),
    ] = False,
    pending_created_after: Annotated[
        str | None,
        Field(
            description=(
                "With include_pending: RFC 3339 time, e.g. 2026-11-19T00:00:00Z; also read pending "
                "results of each results table's schema created at or after it, on any entry."
            )
        ),
    ] = None,
) -> Any:
    """List one explicit page of result records, optionally filtered by entry, schema, or id.

    Records come from V3 GET /result/items. Each item's id is its V3 result id
    (result_…); v3_id repeats it and v2_id is its V2 assay result UUID, or null when
    Benchling does not return it. result_ids takes either namespace; a V2 UUID that cannot
    be mapped is listed in not_found with id_namespace and lookup. results_get and
    results_pending also accept either ID.

    Pending results have no entry until a person accepts them, so entry does not
    list them. include_pending (needs entry) adds pending: the still-pending
    records of every applied result upload plan for the entry in this home, read
    by results_pending and kept when they match schema_id and result_ids.
    pending_created_after T also reads pending results of the result schema of
    each results table on the entry created at or after T (V2 GET /assay-results by
    schemaId and createdAt.gte, keeping records with no entryId). Benchling ties
    those to no entry or table, so they may come from another entry. pending has
    sources (this_home, and schema_window with scope "tenant_wide_schema" and
    entry_scoped false, or null), plans, count, counts (this_home and schema_window),
    items (at most page_size, in the results_pending item shape: id is the V2 UUID;
    each has source this_home or schema_window, deduplicated by V2 id with this_home
    kept),
    truncated, not_found, and next_step. It is the same on every page. Plans
    applied from another home are not known. Reads only.
    """
    if pending_created_after is not None and not include_pending:
        raise ValidationError("pending_created_after applies only with include_pending")
    if include_pending and entry is None:
        raise ValidationError(
            "include_pending needs entry: pending results are found from this home's "
            "upload plans for one entry"
        )
    page = await runtime.service.list_results_by_any_id(
        entry=entry,
        schema_id=schema_id,
        result_ids=result_ids or None,
        page_size=page_size,
        cursor=cursor,
    )
    if include_pending:
        assert entry is not None
        page["pending"] = await runtime.planner.results_list_pending(
            entry,
            schema_id=schema_id,
            result_ids=result_ids or None,
            limit=page_size,
            created_after=pending_created_after,
        )
    return page


_MAX_PAGES_HELP = f"Most pages of 100 results to scan per source, from 1 to {MAX_PAGES_LIMIT} (default {DEFAULT_MAX_PAGES})."


@tool("read")
async def results_find(
    runtime: Runtime,
    *,
    schema: Annotated[
        str,
        Field(description="Result schema ID (assaysch_…) or exact result schema name. Required."),
    ],
    where: Annotated[
        list[str] | None,
        Field(
            description=(
                "FIELD=VALUE; repeatable, all must match. FIELD is a field display name, system name, or "
                "field-definition id. Matched client-side, exactly as text."
            )
        ),
    ] = None,
    created_after: Annotated[
        str | None,
        Field(
            description="RFC 3339 time, e.g. 2026-11-19T00:00:00Z; results created at or after it."
        ),
    ] = None,
    created_before: Annotated[
        str | None, Field(description="RFC 3339 time; results created at or before it.")
    ] = None,
    project: Annotated[
        str | None, Field(description="Project ID. Keeps only results in that project.")
    ] = None,
    creator: Annotated[
        list[str] | None,
        Field(description="Creator user ID (ent_…) or exact handle; repeatable, any of them."),
    ] = None,
    max_pages: Annotated[
        Integer,
        Field(
            description=_MAX_PAGES_HELP,
            json_schema_extra={"minimum": 1, "maximum": MAX_PAGES_LIMIT},
        ),
    ] = DEFAULT_MAX_PAGES,
    cursor: Annotated[
        str | None, Field(description="next_token from a scan that stopped at max_pages.")
    ] = None,
) -> Any:
    """Find results of one schema by field value across entries, grouped by entry.

    Answers "which entries hold this run or tube?". Benchling has no server-side
    filter on a text field value, so the scan sends the filters V3 GET /result/items
    supports (schema, created time, project, creator), reads pages of 100 results
    oldest first, and matches each where FIELD=VALUE locally. A value matches when
    it is exactly VALUE as text; a link field matches on the linked id; a
    multi-value field matches when any value does. Without where every result the
    filters keep is returned.

    entries lists one group per entry, in the order first matched, each with
    entry_id, matched, and results. A pending result has no entry until a person
    accepts it, so pending results are listed under pending and each result has
    status (accepted or pending) and pending. Each result has id and v3_id (the V3
    result_… id, or its V2 UUID if a V2 pending result has no v3Id), entry_id,
    created_at, creator_id, project_id, and matched_fields, the value of each
    where field under its display name. Archived results are
    skipped and counted in archived_skipped.

    The scan reads at most max_pages pages per source. When Benchling has more
    results, complete is false, truncated is true, next_token is set, and limit_note
    says the scan was cut short. Pass next_token as cursor, raise
    max_pages, or narrow the filters. An unknown where field is a
    validation_error listing the schema's fields. Reads only.
    """
    return await find_results(
        runtime.service,
        schema=schema,
        where=where,
        created_after=created_after,
        created_before=created_before,
        project=project,
        creator=creator,
        max_pages=max_pages,
        cursor=cursor,
    )


@tool("read")
async def results_get(
    runtime: Runtime,
    *,
    result_id: Annotated[
        str,
        Field(
            description=(
                "Result id: a V3 result id (result_…) or a V2 assay result UUID, as results_list, "
                "results_pending, and changes_status return."
            )
        ),
    ],
) -> Any:
    """Get one result record by V3 result id (result_…) or V2 assay result UUID.

    Reads V3 GET /result/{id}; a V2 UUID is first mapped to its V3 id with V2
    GET /assay-results:bulk-get. The record adds v3_id (result_…) and v2_id (the
    V2 UUID, or null when Benchling does not return it). An id that cannot be read
    is a not_found error whose details give id_namespace (the namespace passed),
    expected_id_namespace, and lookup (the path used). Pending results are included.
    The record also adds table_check: the results-table row on its entry that links
    it, and whether that row's cells match the record (in_sync or stale; not_compared
    when the row is archived, UNSUBMITTED or HAS_UNSUBMITTED_CHANGES). A stale
    cell adds warnings; ask the person to use Re-sync table in the Benchling UI,
    which the API cannot do. Reads only.
    """
    service = runtime.service
    return await check_result_tables(service, await service.get_result_by_any_id(result_id))


@tool("read")
async def blob_get(
    runtime: Runtime,
    *,
    blob_id: Annotated[
        str,
        Field(
            description="V2 blob UUID or V3 attachment_… ID, not a docpart_… attachment part ID."
        ),
    ],
) -> Any:
    """Get metadata for a blob UUID or attachment_… ID. Nothing is downloaded."""
    return await runtime.service.get_blob(blob_id)


@tool("local")
async def blob_download(
    runtime: Runtime,
    *,
    blob_id: Annotated[str, Field(description="V2 blob UUID or V3 attachment_… ID.")],
    output: Annotated[str, Field(description="Local output file path.")],
    expect_sha256: Annotated[str | None, Field(description="Expected SHA-256 hex digest.")] = None,
    expect_md5: Annotated[str | None, Field(description="Expected MD5 hex digest.")] = None,
    expect_size: Annotated[
        int | None, Field(description="Expected size in bytes.", json_schema_extra={"minimum": 0})
    ] = None,
    compare: Annotated[str | None, Field(description="Local reference file to compare.")] = None,
    force: Annotated[bool, Field(description="Replace an existing output file.")] = False,
) -> Any:
    """Download a blob UUID or attachment_… ID to a file and report size and hashes.

    Compare against caller-supplied expectations or a local reference file.
    Without expectations the summary says verified is false. An existing output
    is kept unless force is given. Benchling is only read.
    """
    return await download_blob(
        runtime.service,
        blob_id,
        output,
        expect_sha256=expect_sha256,
        expect_md5=expect_md5,
        expect_size=expect_size,
        compare=compare,
        force=force,
    )


@tool("read")
async def results_tables(
    runtime: Runtime,
    *,
    reference: EntryReference,
    offset: Annotated[
        int,
        Field(
            description="Result tables to skip. Zero is the first.",
            json_schema_extra={"minimum": 0},
        ),
    ] = 0,
    limit: Annotated[
        int,
        Field(
            description="Most result tables to return, from 1 to 100.",
            json_schema_extra={"minimum": 1, "maximum": 100},
        ),
    ] = 100,
    counts: Annotated[
        bool,
        Field(
            description=(
                "Add part_id, row_count, used_rows, submission_status and placeholder_rows from one V3 "
                "parts listing, as results_capacity reports them. When off, only the V2 entry is read."
            )
        ),
    ] = True,
    name_prefix: Annotated[
        str | None,
        Field(
            description="Keep only tables whose name starts with this text (exact, case-sensitive)."
        ),
    ] = None,
    where: Annotated[
        list[str] | None,
        Field(
            description=(
                "FIELD=VALUE; repeatable, all must match. FIELD is a column display name, system name, or "
                "field-definition id. Adds matching_rows per table."
            )
        ),
    ] = None,
) -> Any:
    """Discover explicit V2 result-table IDs and assigned schemas on one entry.

    Each table_id is a v2_structured_table id (strtbl_…), not a v3_document_part
    id (docpart_…). results_rows maps it with entry; table_get does not take it.

    Run it before a results plan. The results table must exist in the entry
    before results can be written to it. When no table has the result schema,
    create one first with a document plan that inserts a results_table part.

    By default each table also gets part_id (docpart_…), row_count, used_rows,
    submission_status and placeholder_rows, read from one GET
    /entry/{id}/parts/items listing instead of a full entry_inspect. These are
    the numbers results_capacity reports (same helper). placeholder_rows is 1
    when the only row is the empty UNSUBMITTED row of a new table, and
    used_rows is row_count minus placeholder_rows. A table no single part
    matches gets null counts and count_note.

    where reads every row of each selected table and adds matching_rows and
    rows_scanned per table, and rows_scanned in total. The filter is
    client-side: Benchling has no server-side filter on text field values.
    A cell matches when its value is exactly VALUE as text; a link cell matches
    on the linked id. A table without FIELD gets matching_rows null and
    where_note; a FIELD no table has is a validation_error listing the available
    names. Pending results are not table rows and are not counted; use
    results_pending for them. Reads only.

    To export a table, call export with kind="results-table", its table_id as
    part_id, and the containing entry as entry.
    """
    conditions = parse_where(where)
    if conditions and not counts:
        raise ValidationError("where needs counts=true")
    service = runtime.service
    result = await service.list_result_tables(reference, name_prefix=name_prefix)
    if counts:
        await capacity.add_table_counts(
            service, str(result["resolved"]["entry_id"]), result["items"]
        )
    items = result["items"]
    page = items[offset : offset + limit]
    result["items"] = page
    result["pagination"] = _pagination(offset, len(page), len(items))
    if conditions:
        await count_tables(service, result, conditions)
    return result


@tool("read")
async def results_rows(
    runtime: Runtime,
    *,
    part_id: Annotated[
        str,
        Field(
            description=(
                "Results table id: a v3_document_part id (docpart_…) from entry_inspect, or a "
                "v2_structured_table id (strtbl_…) from results_tables with entry."
            )
        ),
    ],
    entry: Annotated[
        str | None,
        Field(
            description=(
                "Entry ID (etr_…), display ID, or URL holding the table. Required with a strtbl_ id; not "
                "used with a docpart_ id."
            )
        ),
    ] = None,
    limit: PageSize = 50,
    cursor: Cursor = None,
    where: Annotated[
        list[str] | None,
        Field(
            description=(
                "FIELD=VALUE; repeatable, all must match. FIELD is a column display name, system name, or "
                "field-definition id. Keeps only matching rows of this page (where_scope: page); use "
                "results_tables with where for whole-table counts."
            )
        ),
    ] = None,
) -> Any:
    """Read one page of rows from a results table.

    Rows come from GET /document-part-results-table/{id}/rows/items, which takes a
    v3_document_part id (docpart_…). A strtbl_ id from results_tables is mapped
    to the matching part on the specified entry, and the response adds table_id and
    listed_id_namespace. It is a validation_error when entry is missing or no
    single part matches. Pass the previous next_token with cursor.

    Each row linked to a result is compared with that result record, column by
    column through fieldDefinitionApiId. SUBMITTED and UNEVALUATED rows are
    compared; archived, UNSUBMITTED and HAS_UNSUBMITTED_CHANGES rows are skipped,
    since they may hold an unsaved edit. A row whose cell disagrees
    carries warning and stale_cells, and the page carries warnings: the notebook
    cell is stale, so ask the person to use Re-sync table in the Benchling UI,
    which the API cannot do. stale_check counts compared and stale rows. Reads only.

    where keeps only the rows of this page that match, and adds scanned (rows
    read) and matched; next_token still pages the underlying table. The filter is
    page-scoped: the reply has where_scope "page" and complete (false while a
    next page exists, with where_scope_note); for whole-table counts use
    results_tables with where, which reads every row. The filter
    is client-side: Benchling has no server-side filter on text field values.
    A cell matches when its value is exactly VALUE as text; a link cell matches
    on the linked id. An unknown FIELD is a validation_error listing the
    available names. Pending results are not table rows. To see them, use
    results_pending, set include_pending on results_list or results_diff, or
    call results_verify with an inline payload.
    """
    conditions = parse_where(where)
    service = runtime.service
    page = await service.list_results_table_rows(part_id, entry=entry, limit=limit, cursor=cursor)
    if conditions:
        page = await filter_page(service, page, conditions)
    return await annotate_rows(service, page)


@tool("read")
async def results_pending(
    runtime: Runtime,
    *,
    entry: Annotated[
        str | None,
        Field(
            description=(
                "Entry ID (etr_…), display ID, or URL. Reads back the records of every applied result "
                "upload plan for that entry in this home."
            )
        ),
    ] = None,
    plan_id: Annotated[
        str | None,
        Field(
            description="Applied result upload plan ID in this home, or a portable plan JSON file."
        ),
    ] = None,
    result_ids: Annotated[
        list[str] | None,
        Field(
            description=(
                "Result id: a V2 assay result UUID (read 200 per request) or a V3 result id (result_…). "
                "Repeat to read several; namespaces may be mixed."
            )
        ),
    ] = None,
    schema_id: Annotated[
        str | None, Field(description="Result schema ID (assaysch_…). Needs created_after.")
    ] = None,
    created_after: Annotated[
        str | None,
        Field(
            description="RFC 3339 time, e.g. 2026-11-19T00:00:00Z; results created at or after it. Used with schema_id."
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(
            description="Rows to list, from 1 to 100.",
            json_schema_extra={"minimum": 1, "maximum": 100},
        ),
    ] = 50,
    cursor: Annotated[
        str | None, Field(description="next_token from the previous page (schema_id only).")
    ] = None,
) -> Any:
    """Read back results, including pending ones, and mark each pending, accepted, or archived.

    Pending results have no entry until a person reviews and accepts them in
    Benchling, so listing results by entry does not find them. Pass
    exactly one of entry, plan_id, result_ids, or schema_id with created_after. Relay
    next_step. Reads only.

    entry is answered from this home's plans and journals, not by Benchling:
    Benchling has no API filter for pending results by entry, and its result
    lists leave a pending result's entry empty until it is accepted. It reads
    back every applied result upload plan (not result updates, and not plans
    that were never applied or failed) whose entry matches, newest first, and
    lists each under plans with plan_id, applied_at, and record_count. Plans
    applied from another home are not known; read those with a bundle path as plan_id
    or with schema_id and created_after.

    Each item has id and v2_id (the V2 assay result UUID) and v3_id (result_…).
    A V3 id is read with V3 GET /result/{id} and matched to its V2 record; it is
    never sent to the V2 assayResultIds filter. Each id not found is listed in
    not_found, and in not_found_details with id_namespace and lookup.
    """
    return await runtime.planner.read_back_results(
        entry=entry,
        plan_id=plan_id,
        result_ids=result_ids or None,
        schema_id=schema_id,
        created_after=created_after,
        limit=limit,
        cursor=cursor,
    )


def _mcp_payload(value: Any) -> Any:
    """Take the MCP payload only as parsed JSON, never as a path to read."""
    if value is None or isinstance(value, dict | list):
        return value
    raise ValidationError(
        "payload must be the bulk-create request body as a JSON object or array, not a path"
    )


@tool("read")
async def results_verify(
    runtime: Runtime,
    *,
    plan_id: Annotated[
        str | None,
        Field(
            description=(
                "Applied result upload plan ID in this home, or a portable plan JSON file. Omit it with "
                "payload."
            )
        ),
    ] = None,
    payload: Annotated[
        Payload,
        Field(
            description=(
                "The JSON body an SDK client sent to V2 POST /assay-results:bulk-create, as a JSON "
                "object: assayResults (each with schemaId, fields, and optional id) and optional tableId. "
                "A list of result objects, or a list of such bodies, also works. Use instead of plan_id, "
                "with result_ids or created_after. Nothing is saved, and only counts and field names are "
                "echoed back."
            )
        ),
    ] = None,
    result_ids: Annotated[
        list[str] | None,
        Field(
            description=(
                "With payload: id of a created result, a V2 assay result UUID or a V3 result id "
                "(result_…). Repeat for each; namespaces may be mixed."
            )
        ),
    ] = None,
    created_after: Annotated[
        str | None,
        Field(
            description=(
                "With payload and no result_ids: RFC 3339 time, e.g. 2026-11-19T00:00:00Z; reads results "
                "of each payload schema created at or after it."
            )
        ),
    ] = None,
    created_before: Annotated[
        str | None,
        Field(description="With created_after: RFC 3339 time; results created at or before it."),
    ] = None,
    entry: Annotated[
        str | None,
        Field(
            description=(
                "With payload: entry ID (etr_…), display ID, or URL. Drops accepted results of other "
                "entries; pending results have no entry and are kept."
            )
        ),
    ] = None,
    sample: Annotated[
        int,
        Field(
            description="Rows to list per category, from 1 to 200.",
            json_schema_extra={"minimum": 1, "maximum": 200},
        ),
    ] = 20,
) -> Any:
    """Diff a result upload plan, or an SDK upload payload, against the records Benchling created.

    Compares planned fields by system name and reports matched, mismatched,
    missing, and extra rows, and which rows are still pending review. Reads only.
    The plan's record ids may be V2 assay result UUIDs or V3 result ids (result_…).
    Each row reports result_id and v2_id (the V2 UUID) and v3_id (result_…), so
    either ID can be passed to results_get or in result_ids on results_pending.

    Pass exactly one of plan_id or payload. A payload is the JSON body an SDK
    client sent to V2 POST /assay-results:bulk-create (assayResults, each with
    schemaId, fields, and an optional client id, plus an optional tableId; at most
    4000 results per body), a list of result objects, or a list of bodies. The
    same diff runs: rows are grouped by schemaId and plan_row_index counts payload
    rows from 0 across bodies. Records are read with result_ids (V2 or V3 ids, mixed) or,
    for each payload schema, with V2 GET /assay-results created at or after
    created_after (and at or before created_before); that list has no entry
    filter. entry drops accepted records of other entries but keeps pending ones,
    because a pending result has no entry until it is accepted. A row with a client
    id is paired with that record first. source has mode payload and the lookup.
    Nothing is saved, and only counts and field names of the payload are echoed back.

    payload is the request body as a JSON object (or array), not a file path.
    """
    if (plan_id is None) == (payload is None):
        raise ValidationError("Pass exactly one of plan_id or payload")
    if plan_id is not None:
        if result_ids or any(value is not None for value in (created_after, created_before, entry)):
            raise ValidationError(
                "result_ids, created_after, created_before, and entry apply only with payload"
            )
        return await runtime.planner.verify_results(plan_id, sample=sample)
    body = _mcp_payload(payload)
    return await runtime.planner.verify_payload(
        body,
        result_ids=result_ids or None,
        created_after=created_after,
        created_before=created_before,
        entry=entry,
        sample=sample,
    )


@tool("local")
async def results_diff(
    runtime: Runtime,
    *,
    left: Annotated[
        str,
        Field(
            description=(
                "Left side: entry ID (etr_…), display ID, or same-tenant URL, optionally followed by "
                ":RUN_VALUE to compare only that run's rows."
            )
        ),
    ],
    right: Annotated[
        str,
        Field(
            description="Right side, in the same form as left. It may be the same entry with a different run value."
        ),
    ],
    run_field: Annotated[
        str | None,
        Field(
            description=(
                "Field holding the run value: display name, system name, or field-definition id. Required "
                "when a side has :RUN_VALUE. Matched like results_rows where."
            )
        ),
    ] = None,
    table: Annotated[
        list[str] | None,
        Field(description="Exact results-table name to compare; repeatable. Default: all."),
    ] = None,
    key: Annotated[
        str | None,
        Field(
            description=(
                "Field or comma-separated fields that pair rows. A link field keys on its linked id, or "
                "its barcode with resolve_barcodes. Default: row position."
            )
        ),
    ] = None,
    fields: Annotated[
        list[str] | None,
        Field(
            description="Field to compare; repeatable. Default: every column except the run field."
        ),
    ] = None,
    resolve_barcodes: Annotated[
        bool,
        Field(
            description="Read container barcodes (100 ids per call) and show them next to container ids."
        ),
    ] = False,
    compare_blobs: Annotated[
        bool,
        Field(
            description="Compare attachment cells by downloaded SHA-256 instead of by id. Downloads."
        ),
    ] = False,
    sample: Annotated[
        int,
        Field(
            description="Rows to list per category, from 1 to 200.",
            json_schema_extra={"minimum": 1, "maximum": 200},
        ),
    ] = 20,
    output: Annotated[
        str | None,
        Field(
            description="Write every difference to this file. Keep existing files unless overwrite is true."
        ),
    ] = None,
    file_format: Annotated[
        str | None, Field(description="File format with output: json or csv.")
    ] = None,
    overwrite: Annotated[
        bool, Field(description="Replace the output file if it already exists.")
    ] = False,
    include_pending: Annotated[
        bool,
        Field(
            description=(
                "Also compare the still-pending results of this home's applied upload plans for each "
                "entry, as rows of the table they were uploaded to."
            )
        ),
    ] = False,
    pending_created_after: Annotated[
        str | None,
        Field(
            description=(
                "With include_pending: RFC 3339 time, e.g. 2026-11-19T00:00:00Z; also read pending "
                "results of each results table's schema created at or after it, on any entry."
            )
        ),
    ] = None,
) -> Any:
    """Diff the results-table rows of two entries, or two runs, table by table.

    Tables pair by exact name, including a trailing number. A name on one side
    only is listed in tables_only_left or tables_only_right. Paired tables with
    different result schemas are listed in schema_mismatch and not compared.
    Rows pair by the key fields, or by position with a warning. A key used more
    than once on either side is not paired; duplicate_keys lists it with the
    row count on each side (key, left, right, left_row_indexes,
    right_row_indexes), so a key unique on one side and repeated on the other
    is still reported. Each table reports counts (left, right, matched,
    only_left, only_right, changed, duplicate_keys) and samples of
    only_left, only_right, and changed fields. Benchling has no server-side
    text-value filter, so run values select rows locally.

    Pending (unaccepted) results are not table rows. include_pending adds them:
    the still-pending records of every applied result upload plan for each entry
    in this home, read as in results_pending, become rows of the
    table they were uploaded to, numbered after its rows and filtered by the run
    value like them. Each such row has pending true and result_id (v3 id), changed
    fields add left_pending or right_pending, counts add pending_left and
    pending_right, and pending gives per side plans, pending, attached,
    not_attached, and not_found. Plans applied from another home are not known.

    pending_created_after T (needs include_pending) also reads pending results
    of each results table's schema created at or after T on any entry (source
    schema_window; this_home rows are marked this_home and win on the same V2 id).
    Benchling ties these to no entry or table: one goes to the only table on that
    side with its schema, and with two or more it is listed in pending_unplaced
    with a warning.

    Supply output and file_format (json or csv) to save every difference on the server. The reply includes path, row count, and SHA-256.
    """
    return await diff_results(
        runtime.service,
        left=left,
        right=right,
        run_field=run_field,
        tables=table,
        key=key,
        fields=fields,
        resolve_barcodes=resolve_barcodes,
        compare_blobs=compare_blobs,
        sample=sample,
        output=output,
        file_format=file_format,
        overwrite=overwrite,
        pending=runtime.planner.entry_pending_results if include_pending else None,
        pending_created_after=pending_created_after,
    )


@tool("read")
async def insights_dashboards_list(
    runtime: Runtime,
    *,
    name: Annotated[
        str | None, Field(description="Exact dashboard name, case-insensitive, not a substring.")
    ] = None,
    creator: Annotated[
        list[str] | None, Field(description="Creator user ID; repeatable, max 100.")
    ] = None,
    limit: StrictPageSize = 50,
    cursor: Cursor = None,
) -> Any:
    """List one page of Insights SQL dashboards, without their blocks.

    Reads are definitions only: no query is run. Use insights_dashboards_get to read a
    dashboard's blocks and their SQL.
    """
    return await insights.list_dashboards(
        runtime.api, name=name, creator=creator, limit=limit, cursor=cursor
    )


@tool("read")
async def insights_dashboards_get(
    runtime: Runtime,
    *,
    dashboard_id: Annotated[
        str, Field(description="SQL dashboard ID, from insights_dashboards_list.")
    ],
) -> Any:
    """Get one Insights SQL dashboard with every block and each block's SQL.

    Blocks are ordered by their index. This returns definitions only; the SQL is not run
    and no query results are returned.
    """
    return await insights.get_dashboard(runtime.api, dashboard_id)


@tool("read")
async def insights_blocks_get(
    runtime: Runtime,
    *,
    block_id: Annotated[
        str, Field(description="SQL dashboard block ID, from insights_dashboards_get.")
    ],
) -> Any:
    """Get one Insights SQL dashboard block and its SQL. The SQL is not run."""
    return await insights.get_block(runtime.api, block_id)


@tool("read")
async def insights_views_list(
    runtime: Runtime,
    *,
    limit: StrictPageSize = 50,
    cursor: Cursor = None,
) -> Any:
    """List one page of custom warehouse views, without their SQL.

    Each row includes exists_in_warehouse, which Benchling updates asynchronously and
    which can be briefly out of date. Use insights_views_get to read a view's SQL.
    """
    return await insights.list_views(runtime.api, limit=limit, cursor=cursor)


@tool("read")
async def insights_views_get(
    runtime: Runtime,
    *,
    view_id: Annotated[
        str, Field(description="Custom warehouse view ID, from insights_views_list.")
    ],
) -> Any:
    """Get one custom warehouse view, its SQL, and whether it exists in the warehouse.

    exists_in_warehouse is updated asynchronously, so it can be briefly out of date.
    This returns the definition only; the SQL is not run.
    """
    return await insights.get_view(runtime.api, view_id)


@tool("local")
async def export(
    runtime: Runtime,
    *,
    kind: Annotated[
        str, Field(description="What to export: table, results-table, or assay-results.")
    ],
    output: Annotated[
        str,
        Field(
            description="Local file path to write. An existing file is kept unless overwrite is set."
        ),
    ],
    format: Annotated[str, Field(description="File format: json or csv.")],
    overwrite: Annotated[bool, Field(description="Replace the file if it already exists.")] = False,
    part_id: Annotated[
        str | None,
        Field(
            description=(
                "Table id. A v3_document_part id (docpart_…) comes from entry_inspect. A "
                "v2_structured_table id (strtbl_…) comes from results_tables and needs entry with kind "
                "results-table."
            )
        ),
    ] = None,
    entry: Annotated[
        str | None,
        Field(
            description=(
                "Entry ID (etr_…), display ID, or URL. Assay-results filter. Also required with a strtbl_ "
                "id from results_tables."
            )
        ),
    ] = None,
    schema_id: Annotated[
        str | None, Field(description="Result schema ID (assaysch_…). Assay results only.")
    ] = None,
    entries: Annotated[
        list[str] | None,
        Field(
            description=(
                "Entry ID (etr_…), display ID, or URL; repeat for several. With kind results-table, "
                "exports every results table of these entries into one file."
            )
        ),
    ] = None,
    folder: Annotated[
        str | None,
        Field(
            description=(
                "Folder ID (lib_…). Exports the results tables of every entry in the folder. May be "
                "narrowed with modified_after and modified_before."
            )
        ),
    ] = None,
    project: Annotated[
        str | None,
        Field(
            description=(
                "Project ID (src_…). Needs modified_after, modified_before, or both. Exports the "
                "results tables of the project's entries modified in that range."
            )
        ),
    ] = None,
    modified_after: Annotated[
        str | None,
        Field(
            description=(
                "Inclusive lower bound on entry modified time, as for entry_list. A bare YYYY-MM-DD is "
                "the start of that UTC day."
            )
        ),
    ] = None,
    modified_before: Annotated[
        str | None,
        Field(
            description=(
                "Inclusive upper bound on entry modified time, as for entry_list. A bare YYYY-MM-DD is "
                "the end of that UTC day."
            )
        ),
    ] = None,
) -> Any:
    """Write a table, results table, or assay results to a local file and return a summary.

    Pages are read internally. The response is the row count, columns, path,
    and SHA-256 checksum, not the rows. Link and entity values are written as
    ids. An unset assay field is empty. An existing file is kept unless
    overwrite is set. Benchling is only read.

    For multiple entries, use kind="results-table" and supply an entries
    array, a folder, or a project plus modified_after and/or
    modified_before. Every results table of those entries goes into one file,
    and each row starts with entry_id, table_name, and table_id. Tables with
    different columns share one column list; a column a table lacks is empty.
    The summary adds entry_count and table_count, and source lists the entries
    and tables. Do not combine these with part_id, entry, or schema_id.
    """
    if multi_entry_requested(entries, folder, project, modified_after, modified_before):
        return await export_entries(
            runtime.service,
            kind=kind,
            path=output,
            file_format=format,
            overwrite=overwrite,
            part_id=part_id,
            entry=entry,
            schema_id=schema_id,
            entries=entries,
            folder=folder,
            project=project,
            modified_after=modified_after,
            modified_before=modified_before,
        )
    return await export_dataset(
        runtime.service,
        kind=kind,
        path=output,
        file_format=format,
        overwrite=overwrite,
        part_id=part_id,
        entry=entry,
        schema_id=schema_id,
    )


_AUDIT_OBJECT_HELP = (
    "Object API id, such as an entry (etr_…) or result (result_…). An entry display ID "
    "or entry URL is resolved first. Repeatable, up to 10."
)


_AUDIT_AFTER_HELP = (
    "Inclusive lower bound on the event time. A bare YYYY-MM-DD is the start of that UTC "
    "day; a timestamp must include a time zone."
)


_AUDIT_BEFORE_HELP = (
    "Inclusive upper bound on the event time. A bare YYYY-MM-DD is the end of that UTC "
    "day; a timestamp must include a time zone."
)


@tool("read")
async def audit_list(
    runtime: Runtime,
    *,
    object: Annotated[list[str] | None, Field(description=_AUDIT_OBJECT_HELP)] = None,
    action: Annotated[
        list[str] | None,
        Field(description="Action display name, such as Created; repeatable, up to 100."),
    ] = None,
    user: Annotated[
        list[str] | None, Field(description="Actor user ID (ent_…); repeatable, up to 100.")
    ] = None,
    reason_code: Annotated[
        list[str] | None, Field(description="Reason code; repeatable, up to 100.")
    ] = None,
    created_after: Annotated[str | None, Field(description=_AUDIT_AFTER_HELP)] = None,
    created_before: Annotated[str | None, Field(description=_AUDIT_BEFORE_HELP)] = None,
    sort: Annotated[
        str,
        Field(
            description="Order: created-asc (oldest first, the default) or created-desc (newest first)."
        ),
    ] = "created-asc",
    limit: StrictPageSize = 50,
    cursor: Cursor = None,
) -> Any:
    """List one page of audit-log records, filtered by object, action, user, reason, or time.

    Reads V3 GET /audit-log/items ([List AuditLog items](https://docs.benchling.com/docs/api/benchling-api/audit-log/list)).
    Each record says who changed what, when, and through which client: action,
    event description, old and new value, user, client name, item, and time.
    summary counts the users, clients, actions, and item types on this page and
    gives its first and last event time. Pass next_token back with cursor.
    With no object, Benchling returns the records the app may read across the
    tenant. These endpoints are beta and may need audit-log or admin access; a
    403 is reported as access_denied with that note. Reads only.
    """
    return await audit.list_audit_log(
        runtime.service,
        objects=object,
        actions=action,
        users=user,
        reason_codes=reason_code,
        created_after=created_after,
        created_before=created_before,
        sort=sort,
        limit=limit,
        cursor=cursor,
    )


@tool("read")
async def audit_get(
    runtime: Runtime,
    *,
    audit_log_id: Annotated[str, Field(description="Audit-log ID, as audit_list returns it.")],
) -> Any:
    """Get one audit-log record by its audit-log ID.

    Reads V3 GET /audit-log/{audit_log_id} ([Get AuditLog by ID](https://docs.benchling.com/docs/api/benchling-api/audit-log/get)).
    The record uses the same keys as audit_list. Reads only.
    """
    return await audit.get_audit_log(runtime.service, audit_log_id)


@tool("local")
async def audit_export(
    runtime: Runtime,
    *,
    object: Annotated[
        str,
        Field(
            description=(
                "One object: an API id such as an entry (etr_…) or result (result_…), or an entry display "
                "ID or entry URL."
            )
        ),
    ],
    output: Annotated[
        str,
        Field(
            description="Local file path to write. An existing file is kept unless overwrite is set."
        ),
    ],
    format: Annotated[str, Field(description="File format: csv or json.")] = "csv",
    overwrite: Annotated[bool, Field(description="Replace the file if it already exists.")] = False,
    action: Annotated[
        list[str] | None,
        Field(description="Action display name, such as Created; repeatable, up to 100."),
    ] = None,
    user: Annotated[
        list[str] | None, Field(description="Actor user ID (ent_…); repeatable, up to 100.")
    ] = None,
    reason_code: Annotated[
        list[str] | None, Field(description="Reason code; repeatable, up to 100.")
    ] = None,
    created_after: Annotated[str | None, Field(description=_AUDIT_AFTER_HELP)] = None,
    created_before: Annotated[str | None, Field(description=_AUDIT_BEFORE_HELP)] = None,
    sort: Annotated[
        str,
        Field(
            description="Order: created-asc (oldest first, the default) or created-desc (newest first)."
        ),
    ] = "created-asc",
    max_events: Annotated[
        Integer,
        Field(
            description="Most records to write. If more match, nothing is written and an error is returned.",
            json_schema_extra={"minimum": 1, "maximum": audit.MAX_EVENTS_LIMIT},
        ),
    ] = audit.DEFAULT_MAX_EVENTS,
) -> Any:
    """Write one object's full change history to a local CSV or JSON file and return a summary.

    Pages through V3 GET /audit-log/items with objectId.anyOf set to the object,
    oldest first by default. It does not call the Benchling audit-log export
    endpoints (V3 POST /audit-log:export, V2 POST /audit/log/{object_id}), which
    start an export task on the tenant. The file holds one row per record: time,
    action, description, old and new value, user, client, item, reason, and
    parents. The response is the event count, path, SHA-256 checksum, and a
    summary of who changed what, when, and through which client, not the rows.
    JSON also stores the summary and the source in the file. An existing file is
    kept unless overwrite is set. Benchling is only read.
    """
    return await audit.export_history(
        runtime.service,
        object_ref=object,
        path=output,
        file_format=format,
        overwrite=overwrite,
        actions=action,
        users=user,
        reason_codes=reason_code,
        created_after=created_after,
        created_before=created_before,
        sort=sort,
        max_events=max_events,
    )


def _parse_column_maps(column_map: Sequence[str]) -> dict[str, str]:
    """Turn ``CSV_COLUMN=FIELD`` items into the planner's column map."""
    mapped: dict[str, str] = {}
    for item in column_map:
        column, separator, field = item.partition("=")
        if not separator or not column.strip() or not field.strip():
            raise ValidationError(
                "Each column_map must be CSV_COLUMN=FIELD",
                details={"map": item},
            )
        key = column.strip()
        if key in mapped:
            raise ValidationError(
                "A CSV column was mapped more than once",
                details={"column": key},
            )
        mapped[key] = field.strip()
    return mapped


@tool("read")
async def results_capacity(
    runtime: Runtime,
    *,
    reference: EntryReference,
    plan_id: Annotated[
        str | None,
        Field(description="Result upload plan ID in this home, or a portable plan JSON file."),
    ] = None,
    spec: Annotated[
        Specification,
        Field(
            description=(
                "Result upload spec as a JSON object, the same one changes_plan takes for the results "
                "family: table_id and assay_results, or batches of them. Only the number of records per "
                "table is used; nothing is saved."
            )
        ),
    ] = None,
    include_schema_pending: Annotated[
        bool,
        Field(
            description=(
                "Also count pending results of each table's schema on any entry since created_after. "
                "Reported only; not used for fits."
            )
        ),
    ] = False,
    created_after: Annotated[
        str | None,
        Field(
            description="RFC 3339 time, e.g. 2026-11-19T00:00:00Z. Used with include_schema_pending."
        ),
    ] = None,
) -> Any:
    """Report how many rows each results table on an entry can still take.

    It is the same check changes_plan runs for the results family before staging
    anything, run on its own. Benchling limits a results table to 1,000 rows
    ("Result tables cannot have more than 1000 rows", Benchling Help, Capture
    data with Results). Pass plan_id or an inline result upload object as spec
    to count planned rows. With neither, it reports current usage. Nothing is saved.

    Each table has table_id, part_id, name, schema_id, row_count (V3 rowCount),
    submission_status, placeholder_rows, used_rows, pending_known, planned, limit,
    remaining_without_pending, remaining_with_pending, and fits. A table whose
    only row is an empty unsubmitted placeholder uses 0 rows. pending_known
    counts still-pending records from this home's applied upload plans for the
    entry. Benchling does not document whether pending results count toward the
    limit, so fits is unknown_pending when the rows fit only if they do not
    count; fits is unknown when no single V3 part matches the table. An already
    applied plan_id adds no planned rows. With include_schema_pending and
    created_after, each table also reports tenant-wide pending_schema with
    pending_schema_scope "tenant_wide" (not entry-scoped and not used for fits).
    It succeeds even when a table does not fit; relay next_step. Reads only.
    """
    return await runtime.planner.results_capacity(
        reference,
        plan_id=plan_id,
        spec=parse_change_specification(spec) if spec is not None else None,
        include_schema_pending=include_schema_pending,
        created_after=created_after,
    )


@tool("local")
async def changes_plan(
    runtime: Runtime,
    *,
    entry: Annotated[
        str | None,
        Field(
            description="Entry ID (etr_…), display ID, or URL. Omit for entry or container plans."
        ),
    ] = None,
    family: Annotated[
        PlanFamily,
        Field(description="Change family: entry, document, table, fields, results, or containers."),
    ],
    spec: Annotated[
        Specification,
        Field(
            description=(
                "Typed change for family, as a JSON object. Document and table changes set operation. "
                "Field changes set schema_fields. Result uploads set table_id (a results table that "
                "already exists in the entry; see results_tables) and assay_results; result field keys "
                "may be system names, field-definition IDs, or schema display names (translated to system "
                'names). An attachment field value may be {"file": PATH} to upload a local file as a blob '
                "at apply. Result updates set operation to update and pass csv_path, id_column, and "
                "column_map. Omit it only when csv_path is set."
            )
        ),
    ] = None,
    csv_path: Annotated[
        str | None,
        Field(
            description="CSV file of result updates. Use with id_column and column_map instead of spec."
        ),
    ] = None,
    id_column: Annotated[
        str | None,
        Field(
            description="CSV column that holds the V3 result id (result_…). Required with csv_path."
        ),
    ] = None,
    column_map: Annotated[
        Sequence[str],
        Field(description="CSV columns mapped to fields, one CSV_COLUMN=FIELD per item."),
    ] = (),
) -> Any:
    """Create an immutable local preview of a change; nothing is written until it is applied.

    spec is the change spec as a JSON object.

    The spec is a typed change, checked before any remote read; an
    invalid one is a validation_error and nothing is written. Result updates can
    instead read a CSV file: id_column names the result id, and each column_map
    names a field by display name, system name, or field-definition id.

    Results need a table first. The results table must exist in the entry
    before results can be written to it. Check with results_tables, create a
    missing table with a document plan that inserts a results_table part (a
    separate write that needs its own approval), then plan the results. A
    results plan whose records name a result schema with no results table on
    the entry fails with results_table_missing; relay its next_step, which
    holds the document plan arguments.

    Inline result uploads pass table_id and assay_results, or batches containing
    table_id and assay_results for each table. This toolkit takes up to 500
    records per table in one plan (Benchling documents 4,000 results per
    bulk-create request). The plan is refused with reason table_capacity_exceeded,
    before any file is staged, when existing plus planned rows would pass a
    table's 1,000-row limit; see results_capacity. Result
    fields accept system names, field-definition IDs, or display names. Display
    names are translated to system names in the plan; ambiguous names are rejected.
    Dropdown values are option IDs (sfso_…), not labels. Link values are read
    at plan time: each linked entity, entry, container, location, box or plate
    must exist, and a schema-constrained link must use the field's allowed
    schema. Request and system-category links are checked as non-empty IDs.
    A missing projectId defaults to the entry's project; if unavailable, set
    projectId explicitly. Explicit null creates creator-only results and some
    tenants reject it with projectId is a required field.
    Created results land pending until accepted in each table. On a result
    attachment field, a value of {"file": PATH} (or a CSV cell file:PATH) uploads
    that local file as a blob at apply and links its blob ID. The preview shows
    the file's base name, size, SHA-256 and MD5, never its path or contents.
    Files over 100 MiB are refused.

    Container plans support operation "create" with schema_id, or "transfer" with
    source_container_id, destination_container_id, and destination_contents.
    Entry plans omit entry and pass entry_template_id, folder_id, and name;
    optional schema_fields are checked against the template schema. Other entry
    families require entry.
    """
    if family == PlanFamily.ENTRY and entry is not None:
        raise ValidationError("Entry creation plans must not specify entry")
    if family not in (PlanFamily.ENTRY, PlanFamily.CONTAINERS) and entry is None:
        raise ValidationError("This change family requires entry")
    if csv_path is not None:
        if spec is not None:
            raise ValidationError("Pass only one of spec or csv_path")
        if family != PlanFamily.RESULTS:
            raise ValidationError("CSV result updates require the results family")
        request = {
            "operation": "update",
            "csv_path": csv_path,
            "id_column": id_column,
            "column_map": _parse_column_maps(column_map),
        }
    else:
        if column_map or id_column is not None:
            raise ValidationError("id_column and column_map require csv_path")
        if spec is None:
            raise ValidationError(
                "A change plan needs spec or csv_path with id_column and column_map"
            )
        request = parse_change_specification(spec)
    return await runtime.planner.plan(entry, family, request)


@tool("benchling")
async def changes_apply(
    runtime: Runtime,
    *,
    plan_id: Annotated[str, Field(description="ID of a plan created for this tenant.")],
) -> Any:
    """Apply a previously previewed plan, re-checking its preconditions first.

    Entry creation returns the new entry ID and web_url (its Benchling web-app
    link, or null). A results upload also returns the entry's web_url; relay
    next_step, which links the entry, to have the person accept the pending
    results in the named table. Planned local files are uploaded as blobs first,
    once each with no retry; their blob IDs are in the journal.
    """
    return await runtime.planner.apply(plan_id)


@tool("local")
async def changes_export(
    runtime: Runtime,
    *,
    plan_id: Annotated[str, Field(description="ID of a plan for this tenant.")],
    output: Annotated[str, Field(description="Path for the self-contained JSON bundle.")],
    force: Annotated[bool, Field(description="Replace the output file if it exists.")] = False,
) -> Any:
    """Export a plan and its journal as one portable JSON bundle.

    The bundle includes the plan checksum and journal, but no credentials or
    state-directory path. An existing output file is kept unless force is set.
    """
    return runtime.repository.export_plan_bundle(plan_id, output, force=force)


@tool("read")
async def changes_status(
    runtime: Runtime,
    *,
    plan_id: Annotated[
        str | None,
        Field(
            description="Plan ID in this home, or a portable plan JSON file or bundle. Omit with task_id."
        ),
    ] = None,
    task_id: Annotated[
        str | None,
        Field(
            description=(
                "Benchling task ID to read instead of a plan, for example one returned by POST "
                "/assay-results:bulk-create. Omit with a plan ID."
            )
        ),
    ] = None,
    wait: Annotated[
        bool,
        Field(description="Poll result tasks, or the task_id task, until completion or timeout."),
    ] = False,
    timeout: Annotated[
        float,
        Field(
            description="Maximum wait, in seconds (0.1-3600).",
            json_schema_extra={"minimum": 0.1, "maximum": 3600},
        ),
    ] = 300.0,
) -> Any:
    """Show plan journal and task status; optionally wait for result tasks.

    Pass exactly one of a plan ID or task_id. A plan ID accepts a local plan ID
    or portable plan file/bundle. For a plain plan file with no sibling journal,
    use `changes_export` in the source home.

    task_id reads any Benchling background task with V2 GET /tasks/{task_id},
    such as one a script started with bulk-create, with the same poller and
    backoff as a plan. It returns task_status, result_state, timed_out, and
    remote_task in full; for a failed task, Benchling's message and errors. For
    assay results it lists the created V2 result IDs in record_ids and
    record_count; another kind of task has response_kind other and its
    response_keys listed but not interpreted. Relay next_step. Reads only.
    """
    if plan_id is not None and task_id is None:
        return await runtime.planner.status(plan_id, wait=wait, timeout=timeout)
    if task_id is not None and plan_id is None:
        return await runtime.planner.task_status(task_id, wait=wait, timeout=timeout)
    raise ValidationError("Pass exactly one of a plan ID or task_id")
