"""Read-only definitions of Benchling Insights dashboards and custom warehouse views.

These commands read V3 routes that list and get SQL dashboards, their blocks, and
warehouse custom views. They return definitions only: each block's SQL and each
view's SQL come back as text. Nothing here runs a query, so no query results are
returned. Every V3 request already sends ``EARLY-ACCESS: true``, which these
routes document as the header that gives access to beta operations.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from .api import BenchlingAPI
from .errors import UpstreamError, ValidationError
from .listing import (
    LIST_LIMIT,
    _items,
    _next_token,
    _text,
    _values,
    check_limit,
    utc_timestamp,
)

DASHBOARDS_PATH = "/sql-dashboard/items"
VIEWS_PATH = "/warehouse-custom-view/items"
MAX_CREATORS = 100

# Benchling API IDs are letters, digits, underscores, and hyphens. Anything else
# is refused before a request, so a value cannot change the request path.
_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def _id(value: object, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value.strip()):
        raise ValidationError(
            f"{label} must be an ID of letters, digits, underscores, or hyphens",
            details={"parameter": label},
        )
    return value.strip()


def _ref_id(value: object) -> Any:
    """The id of a reference object such as a project or creator, or None."""
    if isinstance(value, dict):
        return value.get("id")
    return None


def _dashboard_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "description": item.get("description"),
        "project_id": _ref_id(item.get("project")),
        "creator_id": _ref_id(item.get("creator")),
        "created_at": utc_timestamp(item.get("createdAt")),
        "modified_at": utc_timestamp(item.get("modifiedAt")),
    }


def _block(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "description": item.get("description"),
        "index": item.get("index"),
        "sql_query": item.get("sqlQuery"),
    }


def _view_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "description": item.get("description"),
        "exists_in_warehouse": item.get("existsInWarehouse"),
        "creator_id": _ref_id(item.get("creator")),
        "created_at": utc_timestamp(item.get("createdAt")),
        "modified_at": utc_timestamp(item.get("modifiedAt")),
    }


def _page_params(limit: object, cursor: object) -> dict[str, Any]:
    params: dict[str, Any] = {"pageSize": check_limit(limit)}
    if cursor is not None:
        if not isinstance(cursor, str) or not cursor:
            raise ValidationError("cursor must be a non-empty string")
        params["nextToken"] = cursor
    return params


def _object(payload: dict[str, Any], path: str) -> dict[str, Any]:
    """A single-object reply must carry an id; otherwise it is not the object asked for."""
    identifier = payload.get("id")
    if not isinstance(identifier, str) or not identifier:
        raise UpstreamError(
            "Benchling returned an object without an id",
            details={"path": path, "keys": sorted(payload)},
        )
    return payload


async def _one_page(
    api: BenchlingAPI, path: str, params: dict[str, Any]
) -> tuple[list[dict[str, Any]], str | None]:
    payload = await api.request("GET", path, params=params)
    page = _items(payload, path=path)
    if len(page) > params["pageSize"]:
        raise UpstreamError(
            "Benchling returned more items than pageSize",
            details={"path": path, "page_size": params["pageSize"], "returned": len(page)},
        )
    return page, _next_token(payload)


async def list_dashboards(
    api: BenchlingAPI,
    *,
    name: object = None,
    creator: object = None,
    limit: object = LIST_LIMIT,
    cursor: object = None,
) -> dict[str, Any]:
    """List one page of Insights SQL dashboards, without their blocks."""
    params = _page_params(limit, cursor)
    server_side: list[str] = []
    if name is not None:
        params["name.anyOf"] = _text(name, "name")
        server_side.append("name")
    creators = [
        _id(value, "creator") for value in _values(creator, "creator", maximum=MAX_CREATORS)
    ]
    if creators:
        params["creator.anyOf"] = ",".join(creators)
        server_side.append("creator")
    page, next_token = await _one_page(api, DASHBOARDS_PATH, params)
    return {
        "items": [_dashboard_summary(item) for item in page],
        "next_token": next_token,
        "routing": {
            "api_version": 3,
            "path": DASHBOARDS_PATH,
            "server_side": server_side,
            "client_side": [],
        },
    }


def _ordered_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Blocks in dashboard order. A block without an integer index keeps its place at the end."""

    def key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, int]:
        position, block = pair
        index = block.get("index")
        if isinstance(index, int) and not isinstance(index, bool):
            return (0, index, position)
        return (1, 0, position)

    return [block for _, block in sorted(enumerate(blocks), key=key)]


async def get_dashboard(api: BenchlingAPI, dashboard_id: object) -> dict[str, Any]:
    """Get one Insights SQL dashboard and every block, with each block's SQL."""
    identifier = _id(dashboard_id, "dashboard_id")
    path = f"/sql-dashboard/{quote(identifier, safe='')}"
    dashboard = _object(await api.request("GET", path), path)
    blocks_path = f"{path}/blocks/items"
    payload = await api.request("GET", blocks_path)
    if payload.get("nextToken") not in (None, ""):
        # The route is documented as unpaginated. If Benchling ever pages it, do not
        # present a partial list of blocks as the whole dashboard.
        raise UpstreamError(
            "Benchling paged the dashboard blocks, which this command reads as one list",
            details={"path": blocks_path},
        )
    blocks = _ordered_blocks(_items(payload, path=blocks_path))
    return {
        **_dashboard_summary(dashboard),
        "blocks": [_block(block) for block in blocks],
        "block_count": len(blocks),
    }


async def get_block(api: BenchlingAPI, block_id: object) -> dict[str, Any]:
    """Get one Insights SQL dashboard block and its SQL."""
    identifier = _id(block_id, "block_id")
    block_path = f"/sql-dashboard-block/{quote(identifier, safe='')}"
    block = _object(await api.request("GET", block_path), block_path)
    return _block(block)


async def list_views(
    api: BenchlingAPI,
    *,
    limit: object = LIST_LIMIT,
    cursor: object = None,
) -> dict[str, Any]:
    """List one page of custom warehouse views, without their SQL."""
    params = _page_params(limit, cursor)
    page, next_token = await _one_page(api, VIEWS_PATH, params)
    return {
        "items": [_view_summary(item) for item in page],
        "next_token": next_token,
        "routing": {
            "api_version": 3,
            "path": VIEWS_PATH,
            "server_side": [],
            "client_side": [],
        },
    }


async def get_view(api: BenchlingAPI, view_id: object) -> dict[str, Any]:
    """Get one custom warehouse view, its SQL, and whether it exists in the warehouse."""
    identifier = _id(view_id, "view_id")
    view_path = f"/warehouse-custom-view/{quote(identifier, safe='')}"
    view = _object(await api.request("GET", view_path), view_path)
    return {**_view_summary(view), "view_query": view.get("viewQuery")}
