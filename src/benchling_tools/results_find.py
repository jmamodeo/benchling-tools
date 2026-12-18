"""``results find``: results of one schema matched by field value, grouped by entry.

Benchling has no server-side filter on a text field value of a result: V3
``GET /result/items`` filters by schema, entry, creator, project, created and
modified time, id and link values only. So this read sends the filters the API
does support (``schema.eq``, ``createdAt.gte``/``createdAt.lte``, ``project.eq``,
``creator.anyOf``), pages through the results, and evaluates each
``--where FIELD=VALUE`` locally.

The V3 list is used, not V2 ``GET /assay-results``, because it filters by project
and creator and returns the entry of each result. A pending result has no entry
until a person accepts it, so every result without an entry is marked
``pending``. Whether the unfiltered V3 list returns pending results has not been
checked on a live tenant.

The scan is bounded: at most ``max_pages`` pages of 100 results. When Benchling
still has more pages after that, the reply says the scan was cut short
(``complete`` false, ``truncated`` true, ``next_token`` and ``limit_note``), and
``--cursor`` continues it. The limit applies to each source: the V3 list, then
the V2 list read for pending results.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from datetime import datetime
from typing import Any

from . import listing
from .errors import UpstreamError, ValidationError
from .export import _unwrap_field


def _flatten(value: Any) -> Any:
    """``_unwrap_field``, and a link object (a dict with an ``id``) becomes its id."""
    if isinstance(value, dict) and "value" in value:
        return _flatten(value["value"])
    flat = _unwrap_field(value)
    if isinstance(flat, list):
        return [_flatten(item) for item in flat]
    if isinstance(flat, dict) and isinstance(flat.get("id"), str) and flat["id"]:
        return flat["id"]
    return flat


from .plans.fields import _resolve_field
from .row_filter import _texts, available_fields, parse_where
from .services import BenchlingService

PAGE_SIZE = 100
DEFAULT_MAX_PAGES = 20
MAX_PAGES_LIMIT = 200

FIND_NOTE = (
    "--where is evaluated client-side over the results read, because Benchling has no "
    "server-side filter on text field values. A result without an entry is pending: it "
    "is not in a results table until a person accepts it."
)


def _cursor_state(cursor: object) -> dict[str, Any]:
    """Decode a ``next_token`` from an earlier cut-short scan."""
    if cursor is None:
        return {}
    if not isinstance(cursor, str) or not cursor:
        raise ValidationError("cursor must be a non-empty string")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        state = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise ValidationError("cursor is not a next_token from results find") from exc
    if not isinstance(state, dict) or state.get("kind") != "results_find":
        raise ValidationError("cursor is not a next_token from results find")
    for key in ("v3", "v2"):
        if state.get(key) is not None and not isinstance(state.get(key), str):
            raise ValidationError("cursor is not a next_token from results find")
    for key in ("v3_done", "v2_done"):
        if key in state and not isinstance(state[key], bool):
            raise ValidationError("cursor is not a next_token from results find")
    # Every next_token this command returns has all of these keys, so a cursor
    # without one was cut or edited. Reading a missing key as its default would
    # restart a source or forget the results already reported, and repeat them.
    if any(key not in state for key in ("v3", "v2", "v3_done", "v2_done", "seen")):
        raise ValidationError("cursor is not a next_token from results find")
    seen = state["seen"]
    if not isinstance(seen, list) or any(not isinstance(item, str) for item in seen):
        raise ValidationError("cursor is not a next_token from results find")
    return state


def _encode_cursor(state: dict[str, Any]) -> str:
    raw = json.dumps({"kind": "results_find", **state}, sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _rfc3339(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{label} must be an RFC 3339 date or datetime")
    text = value.strip()
    try:
        datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(
            f"{label} must be an RFC 3339 date or datetime, e.g. 2026-11-19T00:00:00Z"
        ) from exc
    return text


def _schema_ref(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("schema is required: a result schema ID (assaysch_...) or exact name")
    return value.strip()


async def _resolve_schema(service: BenchlingService, schema: str) -> tuple[str, str | None]:
    if schema.startswith("assaysch_"):
        return schema, None
    for prefix in ("es_", "entsch_", "runsch_", "ts_"):
        if schema.startswith(prefix):
            raise ValidationError(
                "schema must be a result schema (assaysch_...) or an exact result schema name",
                details={"schema": schema},
            )
    found = await service.find_schema(schema, kind="result")
    schema_id = (found.get("schema") or {}).get("id")
    if not isinstance(schema_id, str) or not schema_id:
        raise UpstreamError("Benchling returned a result schema without an id")
    return schema_id, schema


async def _creators(service: BenchlingService, creator: object) -> tuple[list[str], list[str]]:
    if creator is None:
        return [], []
    if isinstance(creator, str):
        creator = [creator]
    if not isinstance(creator, list) or any(not isinstance(item, str) for item in creator):
        raise ValidationError("creator must be a list of user IDs or handles")
    refs = [item.strip() for item in creator if item.strip()]
    for ref in refs:
        if ref.startswith("ent_") and not re.fullmatch(r"ent_[A-Za-z0-9_]+", ref):
            raise ValidationError("Invalid user ID", details={"creator": ref})
    handles = [ref for ref in refs if not ref.startswith("ent_")]
    resolved = await listing._resolve_handles(service.api, handles)
    ids = [str(resolved[ref]["id"]) if ref in resolved else ref for ref in refs]
    return list(dict.fromkeys(refs)), list(dict.fromkeys(ids))


def _entry_id(record: dict[str, Any]) -> str | None:
    entry = record.get("entry")
    if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]:
        return str(entry["id"])
    entry_id = record.get("entryId")
    return entry_id if isinstance(entry_id, str) and entry_id else None


def _ref_id(value: object) -> str | None:
    if isinstance(value, dict) and isinstance(value.get("id"), str):
        return str(value["id"])
    return value if isinstance(value, str) and value else None


def _is_archived(record: dict[str, Any]) -> bool:
    return bool(record.get("archived")) or bool(record.get("archiveRecord"))


def _field_id(item: dict[str, Any]) -> str | None:
    definition = item.get("fieldDefinition")
    if isinstance(definition, str) and definition.strip():
        return definition.strip()
    if isinstance(definition, dict) and isinstance(definition.get("id"), str):
        return str(definition["id"])
    return None


def _schema_values(record: dict[str, Any]) -> dict[str, list[Any]] | None:
    """Field-definition id to values, from V3 ``schemaFields``; None when it is not a list."""
    raw = record.get("schemaFields")
    if not isinstance(raw, list):
        return None
    owner = record.get("id")
    values: dict[str, list[Any]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        field_id = _field_id(item)
        if field_id is None:
            continue
        found: list[Any] = []
        if item.get("value") is not None:
            found.append(_flatten(item["value"]))
        linked = item.get("linkedEntityId")
        if isinstance(linked, str) and linked and linked != owner and linked not in found:
            found.append(linked)
        values.setdefault(field_id, []).extend(found)
    return values


def _named_values(record: dict[str, Any]) -> dict[str, list[Any]]:
    """System name or field id to values, from a V2-style ``fields`` map."""
    values: dict[str, list[Any]] = {}
    for key in ("fields", "schemaFields"):
        raw = record.get(key)
        if isinstance(raw, dict):
            for name, value in raw.items():
                if isinstance(name, str):
                    values.setdefault(name, []).append(_flatten(value))
    return values


class _Fields:
    """Resolve ``--where`` fields against one result schema's field definitions."""

    def __init__(self, definitions: list[dict[str, Any]]) -> None:
        self.definitions = definitions

    def bind(self, conditions: list[tuple[str, str]]) -> list[tuple[dict[str, Any], str]]:
        bound: list[tuple[dict[str, Any], str]] = []
        missing: list[str] = []
        for field, value in conditions:
            resolved = _resolve_field(field, self.definitions)
            if resolved is None:
                missing.append(field)
            elif isinstance(resolved, list):
                raise ValidationError(
                    f"where field {field} matches more than one field",
                    details={
                        "field": field,
                        "candidates": [
                            {"name": item.get("name"), "field_definition_id": item.get("id")}
                            for item in resolved
                        ],
                    },
                )
            else:
                bound.append((resolved, value))
        if missing:
            raise ValidationError(
                f"Unknown where field: {', '.join(missing)}",
                details={"unknown_fields": missing, **available_fields(self.definitions)},
            )
        return bound

    @staticmethod
    def label(definition: dict[str, Any]) -> str:
        for key in ("name", "systemName", "id"):
            value = definition.get(key)
            if isinstance(value, str) and value:
                return value
        return ""

    @staticmethod
    def record_values(record: dict[str, Any], definition: dict[str, Any]) -> list[Any] | None:
        """The record's values for one field, or None when the record has no such field."""
        field_id = definition.get("id")
        schema_values = _schema_values(record)
        if schema_values is not None:
            if isinstance(field_id, str) and field_id in schema_values:
                return schema_values[field_id]
            return None
        named = _named_values(record)
        for key in (field_id, definition.get("systemName"), definition.get("name")):
            if isinstance(key, str) and key in named:
                return named[key]
        return None


def _matches(record: dict[str, Any], bound: list[tuple[dict[str, Any], str]]) -> bool:
    for definition, expected in bound:
        values = _Fields.record_values(record, definition)
        if values is None:
            return False
        texts = {text for value in values for text in _texts(value)} if values else {""}
        if expected not in texts:
            return False
    return True


def _item(record: dict[str, Any], bound: list[tuple[dict[str, Any], str]]) -> dict[str, Any]:
    entry_id = _entry_id(record)
    status = "archived" if _is_archived(record) else ("accepted" if entry_id else "pending")
    matched: dict[str, Any] = {}
    for definition, _ in bound:
        values = _Fields.record_values(record, definition) or []
        matched[_Fields.label(definition)] = values[0] if len(values) == 1 else (values or None)
    result_id = record.get("id")
    return {
        "id": result_id,
        "v3_id": result_id if isinstance(result_id, str) else None,
        "status": status,
        "pending": status == "pending",
        "entry_id": entry_id,
        "created_at": record.get("createdAt"),
        "creator_id": _ref_id(record.get("creator")),
        "project_id": _ref_id(record.get("project")) or _ref_id(record.get("projectId")),
        "matched_fields": matched,
    }


def _check_next_token(token: object, path: str) -> None:
    """A next token is a string, or null or empty at the end of the list."""
    if token is not None and not isinstance(token, str):
        raise UpstreamError(
            "Benchling returned a pagination token that is not a string",
            details={"path": path},
        )


async def find_results(
    service: BenchlingService,
    *,
    schema: object,
    where: object = None,
    created_after: object = None,
    created_before: object = None,
    project: object = None,
    creator: object = None,
    max_pages: int = DEFAULT_MAX_PAGES,
    cursor: object = None,
) -> dict[str, Any]:
    """Scan one result schema's results and group the matches by entry."""
    schema_ref = _schema_ref(schema)
    conditions = parse_where(where)
    after = _rfc3339(created_after, "created_after")
    before = _rfc3339(created_before, "created_before")
    if isinstance(max_pages, bool) or not isinstance(max_pages, int):
        raise ValidationError("max_pages must be an integer")
    if not 1 <= max_pages <= MAX_PAGES_LIMIT:
        raise ValidationError(f"max_pages must be between 1 and {MAX_PAGES_LIMIT}")
    state = _cursor_state(cursor)
    if project is not None and (not isinstance(project, str) or not project.strip()):
        raise ValidationError("project must be a project ID")
    project_id = project.strip() if isinstance(project, str) else None

    schema_id, schema_name = await _resolve_schema(service, schema_ref)
    creator_refs, creator_ids = await _creators(service, creator)

    detail = await service.get_schema(schema_id)
    raw = detail.get("field_definitions")
    definitions = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    if schema_name is None:
        name = (detail.get("schema") or {}).get("name")
        schema_name = name if isinstance(name, str) else None
    bound = _Fields(definitions).bind(conditions)

    params: dict[str, Any] = {
        "schema.eq": schema_id,
        "pageSize": PAGE_SIZE,
        "sort": "createdAt:asc",
    }
    if after:
        params["createdAt.gte"] = after
    if before:
        params["createdAt.lte"] = before
    if project_id:
        params["project.eq"] = project_id
    if creator_ids:
        params["creator.anyOf"] = ",".join(creator_ids)
    token: str | None = state.get("v3")
    v2_token: str | None = state.get("v2")
    v3_done = bool(state.get("v3_done"))
    v2_done = bool(state.get("v2_done"))
    seen_tokens: set[str] = set()
    seen_v2_tokens: set[str] = set()
    pages_read = 0
    v2_pages_read = 0
    scanned = 0
    v2_scanned = 0
    archived_skipped = 0
    matched: list[dict[str, Any]] = []
    # Ids already reported by earlier calls of a continued scan, so a pending result
    # the V3 list returned before the cut is not added again from the V2 list.
    seen_ids: set[str] = {item for item in state.get("seen", [])}

    def keep(record: dict[str, Any]) -> None:
        nonlocal archived_skipped
        if _is_archived(record):
            archived_skipped += 1
            return
        if _matches(record, bound):
            item = _item(record, bound)
            matched.append(item)
            if isinstance(item["id"], str):
                seen_ids.add(item["id"])

    while not v3_done and pages_read < max_pages:
        page = await service._result_page(params, cursor=token)
        pages_read += 1
        records = page["items"]
        if page.get("items_missing") or not isinstance(records, list):
            raise UpstreamError(
                "Benchling returned an unexpected result list response",
                details={"path": "/result/items"},
            )
        if any(not isinstance(record, dict) for record in records):
            raise UpstreamError(
                "Benchling returned an unexpected result list response",
                details={"path": "/result/items"},
            )
        for record in records:
            scanned += 1
            keep(record)
        _check_next_token(page.get("raw_next_token", page.get("next_token")), "/result/items")
        next_token = page.get("next_token")
        if not next_token:
            token = None
            v3_done = True
            break
        if next_token in seen_tokens or next_token == token:
            raise UpstreamError(
                "Benchling returned a repeated pagination token",
                details={"path": "/result/items"},
            )
        seen_tokens.add(next_token)
        token = next_token

    # Pending results have no entry. Whether the V3 list returns them is not
    # documented, so V2 GET /assay-results, which lists pending results, is read
    # too and its pending records that the V3 list did not return are added.
    v2_params: dict[str, Any] = {
        "schemaId": schema_id,
        "sort": "createdAt:asc",
        "pageSize": PAGE_SIZE,
    }
    if after:
        v2_params["createdAt.gte"] = after
    if before:
        v2_params["createdAt.lte"] = before
    while v3_done and not v2_done and v2_pages_read < max_pages:
        query = dict(v2_params)
        if v2_token:
            query["nextToken"] = v2_token
        payload = await service.api.request("GET", "/assay-results", version=2, params=query)
        v2_pages_read += 1
        records = payload.get("assayResults")
        if not isinstance(records, list) or any(not isinstance(r, dict) for r in records):
            raise UpstreamError("Benchling returned an unexpected result list response")
        for record in records:
            v2_scanned += 1
            if _entry_id(record) is not None:
                continue
            if project_id and record.get("projectId") != project_id:
                continue
            if creator_ids and _ref_id(record.get("creator")) not in creator_ids:
                continue
            v3_id = record.get("v3Id")
            if isinstance(v3_id, str) and v3_id in seen_ids:
                continue
            if isinstance(record.get("id"), str) and record["id"] in seen_ids:
                continue
            before_count = len(matched)
            keep({**record, "id": v3_id if isinstance(v3_id, str) and v3_id else record.get("id")})
            if len(matched) > before_count and isinstance(record.get("id"), str):
                matched[-1]["v2_id"] = record["id"]
                seen_ids.add(record["id"])
        _check_next_token(payload.get("nextToken"), "/assay-results")
        next_token = payload.get("nextToken") or None
        if not next_token:
            v2_token = None
            v2_done = True
            break
        if next_token in seen_v2_tokens or next_token == v2_token:
            raise UpstreamError(
                "Benchling returned a repeated pagination token",
                details={"path": "/assay-results"},
            )
        seen_v2_tokens.add(next_token)
        v2_token = next_token
    matched.sort(key=lambda item: str(item.get("created_at") or ""))

    groups: dict[str, list[dict[str, Any]]] = {}
    pending: list[dict[str, Any]] = []
    for item in matched:
        if item["entry_id"] is None:
            pending.append(item)
        else:
            groups.setdefault(str(item["entry_id"]), []).append(item)
    entries = [
        {"entry_id": entry_id, "matched": len(items), "results": items}
        for entry_id, items in groups.items()
    ]
    complete = v3_done and v2_done
    next_cursor = (
        None
        if complete
        else _encode_cursor(
            {
                "v3": token,
                "v3_done": v3_done,
                "v2": v2_token,
                "v2_done": v2_done,
                "seen": sorted(seen_ids),
            }
        )
    )
    result: dict[str, Any] = {
        "schema_id": schema_id,
        "schema_name": schema_name,
        "filters": {
            "created_after": after,
            "created_before": before,
            "project": project_id,
            "creators": creator_refs,
            "creator_ids": creator_ids,
        },
        "where": {
            "conditions": [{"field": field, "value": value} for field, value in conditions],
            "client_side": True,
            "note": FIND_NOTE,
        },
        "pages_read": pages_read,
        "max_pages": max_pages,
        "scanned": scanned,
        "archived_skipped": archived_skipped,
        "matched": len(matched),
        "entry_count": len(entries),
        "pending_count": len(pending),
        "entries": entries,
        "pending": pending,
        "complete": complete,
        "truncated": not complete,
        "next_token": next_cursor,
        "v2_pending_pages_read": v2_pages_read,
        "v2_pending_scanned": v2_scanned,
    }
    if not complete:
        result["limit_note"] = (
            f"The scan stopped at max_pages={max_pages} pages per source "
            f"({scanned} results read from the V3 list, {v2_scanned} from the V2 list) "
            "and Benchling has more results for these filters. The groups above cover only "
            "the results read. Narrow the scan with --created-after, --created-before, "
            "--project or --creator, raise --max-pages, or continue with --cursor NEXT_TOKEN."
        )
    return result
