"""Read Benchling audit-log records and write one object's change history locally.

Reads V3 `GET /audit-log/items` and `GET /audit-log/{audit_log_id}`. The
`objectId.anyOf` filter names the objects whose history is returned. The V2
and V3 audit-log export endpoints start an asynchronous export task on the
tenant, so this module does not call them: `audit export` pages through the
audit-log items itself and writes the file on this machine. Benchling is only
read.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import listing
from .errors import AccessError, NotFoundError, UpstreamError, ValidationError
from .redact import redact_text
from .services import BenchlingService

LIST_PATH = "/audit-log/items"
OBJECT_LIMIT = 10
FILTER_LIMIT = 100
DEFAULT_MAX_EVENTS = 10_000
MAX_EVENTS_LIMIT = 1_000_000
EXPORT_PAGE_SIZE = 100
SORTS = {
    "created-asc": "createdAt:asc",
    "created-desc": "createdAt:desc",
    "createdat:asc": "createdAt:asc",
    "createdat:desc": "createdAt:desc",
}
FORMATS = {"csv", "json"}

_API_ID = re.compile(r"^[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_-]+$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_DISPLAY_ID = re.compile(r"^[A-Za-z][A-Za-z0-9]*-?\d+$")
_AUDIT_ID = re.compile(r"^[A-Za-z0-9_.:-]+$")

# (output key, API field). Order is also the CSV column order.
COLUMNS: tuple[tuple[str, str], ...] = (
    ("created_at", "createdAt"),
    ("audit_log_id", "id"),
    ("action", "action"),
    ("event_description", "eventDescription"),
    ("user_name", "userName"),
    ("user_handle", "userHandle"),
    ("user_id", "userId"),
    ("delegate_user", "delegateUser"),
    ("client_name", "clientName"),
    ("client_id", "clientId"),
    ("item", "item"),
    ("item_id", "itemId"),
    ("item_type", "itemType"),
    ("item_developer_id", "itemDeveloperId"),
    ("old_value", "oldValue"),
    ("new_value", "newValue"),
    ("reason_code", "reasonCode"),
    ("reason_comment", "reasonComment"),
    ("electronically_signed", "electronicallySigned"),
    ("transaction_id", "transactionId"),
    ("ip_address", "ipAddress"),
    ("parent_item_1", "parentItem1"),
    ("parent_item_1_type", "parentItem1Type"),
    ("parent_item_2", "parentItem2"),
    ("parent_item_2_type", "parentItem2Type"),
    ("parent_item_3", "parentItem3"),
    ("parent_item_3_type", "parentItem3Type"),
)
COLUMN_NAMES = [name for name, _ in COLUMNS]

ACCESS_NOTE = (
    "Benchling denied access to the audit log. The audit-log endpoints are beta, and the "
    "app may need audit-log or admin access that it does not have."
)


def normalize(record: dict[str, Any]) -> dict[str, Any]:
    """One audit-log record with snake_case keys, in a stable column order."""
    return {name: record.get(field) for name, field in COLUMNS}


def _values(value: object, label: str, maximum: int) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw: list[object] = [value]
    elif isinstance(value, list | tuple):
        raw = list(value)
    else:
        raise ValidationError(f"{label} must be a string or a list of strings")
    values: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError(f"{label} must be a non-empty string")
        text = item.strip()
        if "," in text:
            raise ValidationError(f"{label} must not contain a comma", details={label: text})
        if text not in values:
            values.append(text)
    if len(values) > maximum:
        raise ValidationError(
            f"At most {maximum} {label} values can be sent", details={"count": len(values)}
        )
    return values


def _bound(value: object, label: str, *, end_of_day: bool) -> tuple[str, datetime] | None:
    """A UTC RFC 3339 bound. A bare date is the start or end of that UTC day."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{label} must be YYYY-MM-DD or an RFC 3339 timestamp")
    text = value.strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        text = f"{text}T23:59:59Z" if end_of_day else f"{text}T00:00:00Z"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError(f"{label} must be YYYY-MM-DD or an RFC 3339 timestamp") from exc
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        raise ValidationError(
            f"{label} has no time zone. Use YYYY-MM-DD or an RFC 3339 timestamp with a "
            "zone, such as 2026-06-15T12:00:00Z."
        )
    utc = parsed.astimezone(UTC)
    return utc.isoformat().replace("+00:00", "Z"), utc


def _sort(value: object) -> str:
    if value is None:
        return "createdAt:asc"
    key = value.strip().casefold() if isinstance(value, str) else ""
    if key in SORTS:
        return SORTS[key]
    raise ValidationError(
        "sort must be created-asc or created-desc",
        details={"sort": value if isinstance(value, str) else None},
    )


async def resolve_object(service: BenchlingService, reference: object) -> dict[str, Any]:
    """Turn one object reference into the API id sent as `objectId.anyOf`.

    An entry ID (`etr_…`), an entry display ID, or an entry URL on this tenant is
    resolved to the entry's API id. Any other API id or UUID is sent as given.
    """
    if not isinstance(reference, str) or not reference.strip():
        raise ValidationError("object must be a non-empty string")
    text = reference.strip()
    if "," in text:
        raise ValidationError("object must not contain a comma", details={"object": text})
    entry_like = text.startswith("etr_") or text.startswith(("http://", "https://"))
    if entry_like or (not _API_ID.fullmatch(text) and not _UUID.fullmatch(text)):
        if not entry_like and not _DISPLAY_ID.fullmatch(text):
            raise ValidationError(
                "object must be an API id, a UUID, an entry display ID, or an entry URL",
                details={"object": text},
            )
        resolved = await service.resolve_entry(text)
        return {
            "input": text,
            "object_id": str(resolved["entry_id"]),
            "resolved_by": "entry",
            "display_id": resolved.get("display_id"),
        }
    return {"input": text, "object_id": text, "resolved_by": "as_given", "display_id": None}


async def resolve_objects(
    service: BenchlingService, objects: object, *, required: bool = False
) -> list[dict[str, Any]]:
    """Resolve every object reference; duplicates by API id are kept once."""
    refs = _values(objects, "object", OBJECT_LIMIT)
    if required and not refs:
        raise ValidationError("object is required")
    resolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ref in refs:
        item = await resolve_object(service, ref)
        if item["object_id"] not in seen:
            seen.add(item["object_id"])
            resolved.append(item)
    return resolved


def _reraise(exc: Exception) -> Exception:
    if isinstance(exc, AccessError):
        details = dict(exc.details)
        details["hint"] = ACCESS_NOTE
        return AccessError(ACCESS_NOTE, details=details)
    return exc


def _filters(
    *,
    actions: object,
    users: object,
    reason_codes: object,
    created_after: object,
    created_before: object,
) -> tuple[dict[str, Any], dict[str, Any]]:
    params: dict[str, Any] = {}
    echoed: dict[str, Any] = {}
    for key, value, label in (
        ("action.anyOf", actions, "action"),
        ("userId.anyOf", users, "user"),
        ("reasonCode.anyOf", reason_codes, "reason_code"),
    ):
        values = _values(value, label, FILTER_LIMIT)
        if values:
            if label == "user":
                bad = [v for v in values if not v.startswith("ent_")]
                if bad:
                    raise ValidationError(
                        "user must be a user API id (ent_…); users get HANDLE returns it",
                        details={"user": bad},
                    )
            params[key] = ",".join(values)
        echoed[label] = values
    after = _bound(created_after, "created_after", end_of_day=False)
    before = _bound(created_before, "created_before", end_of_day=True)
    if after is not None:
        params["createdAt.gte"] = after[0]
    if before is not None:
        params["createdAt.lte"] = before[0]
    # Compare the parsed times, not their text: "...00.5Z" sorts before "...00Z".
    if after is not None and before is not None and after[1] > before[1]:
        raise ValidationError("created_after is later than created_before")
    echoed["created_after"] = after[0] if after is not None else None
    echoed["created_before"] = before[0] if before is not None else None
    return params, echoed


async def list_audit_log(
    service: BenchlingService,
    *,
    objects: object = None,
    actions: object = None,
    users: object = None,
    reason_codes: object = None,
    created_after: object = None,
    created_before: object = None,
    sort: object = None,
    limit: object = 50,
    cursor: object = None,
) -> dict[str, Any]:
    """Return one page of audit-log records with the server-side filters applied."""
    page_size = listing.check_limit(limit)
    order = _sort(sort)
    resolved = await resolve_objects(service, objects)
    params, echoed = _filters(
        actions=actions,
        users=users,
        reason_codes=reason_codes,
        created_after=created_after,
        created_before=created_before,
    )
    params = {"pageSize": page_size, "sort": order, **params}
    if resolved:
        params["objectId.anyOf"] = ",".join(item["object_id"] for item in resolved)
    if cursor is not None:
        if not isinstance(cursor, str) or not cursor:
            raise ValidationError("cursor must be a non-empty string")
        params["nextToken"] = cursor
    try:
        payload = await service.api.request("GET", LIST_PATH, params=params)
    except (AccessError, NotFoundError) as exc:
        raise _reraise(exc) from exc
    items = payload.get("items")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise UpstreamError(
            "Benchling audit-log response has an unexpected shape",
            details={"path": LIST_PATH, "keys": sorted(payload)},
        )
    token = payload.get("nextToken")
    if token is not None and not isinstance(token, str):
        raise UpstreamError("Benchling returned a pagination token that is not a string")
    token = token or None
    records = [normalize(item) for item in items]
    return {
        "items": records,
        "summary": summarize(records),
        "next_token": token,
        "objects": resolved,
        "filters": {**echoed, "sort": order},
        "routing": {
            "api_version": 3,
            "path": LIST_PATH,
            "server_side": [
                "object",
                "action",
                "user",
                "reason_code",
                "created_after",
                "created_before",
                "sort",
            ],
            "client_side": [],
        },
    }


async def get_audit_log(service: BenchlingService, audit_log_id: object) -> dict[str, Any]:
    """Return one audit-log record by its audit-log ID."""
    if not isinstance(audit_log_id, str) or not _AUDIT_ID.fullmatch(audit_log_id.strip()):
        raise ValidationError("audit_log_id must be an audit-log ID from audit list")
    path = f"/audit-log/{quote(audit_log_id.strip(), safe='')}"
    try:
        payload = await service.api.request("GET", path)
    except AccessError as exc:
        raise _reraise(exc) from exc
    if not isinstance(payload.get("id"), str):
        raise UpstreamError(
            "Benchling audit-log response has an unexpected shape",
            details={"path": path, "keys": sorted(payload)},
        )
    return normalize(dict(payload))


def _counts(records: Iterable[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    counter = Counter(str(r[key]) if r.get(key) not in (None, "") else None for r in records)
    ordered = sorted(counter.items(), key=lambda pair: (-pair[1], pair[0] or ""))
    return [{"value": value, "count": count} for value, count in ordered]


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Who changed what, when, and through which client, counted over these records."""
    times = sorted(str(r["created_at"]) for r in records if r.get("created_at"))
    users: dict[str, dict[str, Any]] = {}
    for record in records:
        user_id = record.get("user_id")
        key = str(user_id) if user_id else ""
        entry = users.setdefault(
            key,
            {
                "user_id": user_id,
                "user_handle": record.get("user_handle"),
                "user_name": record.get("user_name"),
                "count": 0,
            },
        )
        entry["count"] += 1
    return {
        "events": len(records),
        "first_event_at": times[0] if times else None,
        "last_event_at": times[-1] if times else None,
        "users": sorted(users.values(), key=lambda u: (-int(u["count"]), str(u["user_id"] or ""))),
        "clients": _counts(records, "client_name"),
        "actions": _counts(records, "action"),
        "items": _counts(records, "item_type"),
    }


def _format(value: object) -> str:
    key = value.strip().casefold() if isinstance(value, str) else ""
    if key in FORMATS:
        return key
    raise ValidationError(
        "format must be csv or json", details={"format": value if isinstance(value, str) else None}
    )


def _max_events(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_EVENTS_LIMIT:
        raise ValidationError(f"max_events must be between 1 and {MAX_EVENTS_LIMIT}")
    return value


def _destination(value: object, *, overwrite: bool) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("path must be a non-empty string")
    path = Path(value.strip()).expanduser().resolve()
    if path.exists() and not path.is_file():
        raise ValidationError("Export path is not a file", details={"path": str(path)})
    if path.exists() and not overwrite:
        raise ValidationError(
            "Refusing to overwrite an existing file without overwrite",
            details={"path": str(path)},
        )
    if not path.parent.is_dir():
        raise ValidationError("Export directory does not exist", details={"path": str(path)})
    return path


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, int | float):
        return str(value)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _render(
    records: list[dict[str, Any]],
    *,
    file_format: str,
    source: dict[str, Any],
    summary: dict[str, Any],
) -> bytes:
    if file_format == "json":
        document = {
            "kind": "audit-history",
            "source": source,
            "summary": summary,
            "columns": COLUMN_NAMES,
            "events": records,
        }
        return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(COLUMN_NAMES)
    for record in records:
        writer.writerow([_csv_cell(record[column]) for column in COLUMN_NAMES])
    return buffer.getvalue().encode("utf-8")


def _write(path: Path, payload: bytes, *, overwrite: bool) -> None:
    """Write ``payload`` atomically; without overwrite an existing file is kept."""
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.partial")
    try:
        temporary.write_bytes(payload)
        if overwrite:
            os.replace(temporary, path)
        else:
            try:
                os.link(temporary, path)
            except FileExistsError as exc:
                raise ValidationError(
                    "Refusing to overwrite an existing file without overwrite",
                    details={"path": str(path)},
                ) from exc
    except ValidationError:
        raise
    except OSError as exc:
        raise ValidationError(
            "Could not write audit export file",
            details={"path": str(path), "reason": redact_text(str(exc))},
        ) from exc
    finally:
        temporary.unlink(missing_ok=True)


async def _audit_pages(
    service: BenchlingService, query: dict[str, Any]
) -> AsyncIterator[dict[str, Any]]:
    """Yield audit-log records across nextToken pages, like ``BenchlingAPI.paginate``.

    Unlike the shared pager, a nextToken that is present but not a string, such as
    ``0`` or ``false``, is an upstream error rather than the end of the list, so a
    malformed token cannot end the export early.
    """
    params = dict(query)
    seen_tokens: set[str] = set()
    while True:
        payload = await service.api.request("GET", LIST_PATH, params=params)
        items = payload.get("items")
        if not isinstance(items, list):
            raise UpstreamError(
                "Benchling pagination response has an unexpected shape",
                details={"path": LIST_PATH, "expected_key": "items", "keys": sorted(payload)},
            )
        for item in items:
            if not isinstance(item, dict):
                raise UpstreamError("Benchling returned a non-object list item")
            yield item
        token = payload.get("nextToken")
        if token is None or token == "":
            return
        if not isinstance(token, str):
            raise UpstreamError("Benchling returned a pagination token that is not a string")
        if token in seen_tokens:
            raise UpstreamError(
                "Benchling returned a repeated pagination token",
                details={"path": LIST_PATH},
            )
        seen_tokens.add(token)
        params["nextToken"] = token


async def export_history(
    service: BenchlingService,
    *,
    object_ref: object,
    path: object,
    file_format: object = "csv",
    overwrite: object = False,
    actions: object = None,
    users: object = None,
    reason_codes: object = None,
    created_after: object = None,
    created_before: object = None,
    sort: object = None,
    max_events: object = DEFAULT_MAX_EVENTS,
) -> dict[str, Any]:
    """Write one object's full audit history to a local CSV or JSON file.

    Pages through ``GET /audit-log/items`` filtered by ``objectId.anyOf``. If more
    than ``max_events`` records match, nothing is written and a validation error
    reports it, so a partial history is never saved as if it were complete.
    """
    selected_format = _format(file_format)
    if not isinstance(overwrite, bool):
        raise ValidationError("overwrite must be true or false")
    cap = _max_events(max_events)
    order = _sort(sort)
    if isinstance(object_ref, list | tuple):
        if len(object_ref) != 1:
            raise ValidationError("audit export takes exactly one object")
        object_ref = object_ref[0]
    resolved = await resolve_objects(service, object_ref, required=True)
    params, echoed = _filters(
        actions=actions,
        users=users,
        reason_codes=reason_codes,
        created_after=created_after,
        created_before=created_before,
    )
    destination = _destination(path, overwrite=overwrite)
    query = {
        "pageSize": EXPORT_PAGE_SIZE,
        "sort": order,
        "objectId.anyOf": resolved[0]["object_id"],
        **params,
    }
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        async for item in _audit_pages(service, query):
            record = normalize(item)
            record_id = record.get("audit_log_id")
            if isinstance(record_id, str):
                if record_id in seen:
                    continue
                seen.add(record_id)
            records.append(record)
            if len(records) > cap:
                raise ValidationError(
                    "More audit-log records match than max_events allows; nothing was written. "
                    "Raise max_events or narrow the time range.",
                    details={"max_events": cap},
                )
    except AccessError as exc:
        raise _reraise(exc) from exc
    summary = summarize(records)
    source = {
        "object": resolved[0],
        "filters": {**echoed, "sort": order},
        "api_version": 3,
        "path": LIST_PATH,
    }
    payload = _render(records, file_format=selected_format, source=source, summary=summary)
    _write(destination, payload, overwrite=overwrite)
    return {
        "kind": "audit-history",
        "format": selected_format,
        "path": str(destination),
        "event_count": len(records),
        "columns": COLUMN_NAMES,
        "checksum": hashlib.sha256(payload).hexdigest(),
        "checksum_algorithm": "sha256",
        "source": source,
        "summary": summary,
    }
