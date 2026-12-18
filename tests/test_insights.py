"""Insights dashboard, block, and custom warehouse view reads, with mocked HTTP."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from conftest import runtime_for
from fake_benchling import FakeBenchling
from mcp.shared.memory import create_connected_server_and_client_session as Client
from typer.testing import CliRunner

from benchling_tools import cli, insights
from benchling_tools.errors import AccessError, NotFoundError, UpstreamError, ValidationError
from benchling_tools.mcp_server import RuntimePool, build_mcp_server

CREATOR = {"__typename": "PrincipalRef", "id": "ent_creator1"}
DASHBOARD = {
    "__typename": "SqlDashboard",
    "id": "sqldash_1",
    "name": "Assay overview",
    "description": "Weekly assay counts",
    "project": {"__typename": "ProjectRef", "id": "src_project1"},
    "creator": CREATOR,
    "createdAt": "2026-01-02T03:04:05+00:00",
    "modifiedAt": "2026-01-03T03:04:05Z",
    "blocks": "/api/v3/sql-dashboard/sqldash_1/blocks/items",
}
BLOCKS = [
    {"id": "sqlblk_b", "name": "Second", "description": None, "index": 1, "sqlQuery": "select 2"},
    {"id": "sqlblk_a", "name": "First", "description": "d", "index": 0, "sqlQuery": "select 1"},
    {"id": "sqlblk_c", "name": "No index", "index": None, "sqlQuery": "select 3"},
]
VIEW = {
    "__typename": "WarehouseCustomView",
    "id": "whview_1",
    "name": "entity_with_creator_names",
    "description": "Entities and creators",
    "existsInWarehouse": True,
    "creator": CREATOR,
    "createdAt": "2026-02-01T00:00:00Z",
    "modifiedAt": None,
    "viewQuery": "select entity.id, principal.name from stagingtx.entity entity",
}


class InsightsRoutes:
    """Serve the V3 Insights routes in front of the shared fake."""

    def __init__(self, fake: FakeBenchling) -> None:
        self.fake = fake
        self.responses: dict[str, tuple[int, Any]] = {}
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(("/api/v3/sql-dashboard", "/api/v3/warehouse-custom-view")):
            self.requests.append(request)
            status, payload = self.responses.get(path, (404, {"error": {"message": "missing"}}))
            return httpx.Response(status, json=payload, request=request)
        return self.fake.handler(request)


@pytest.fixture
def routes(fake: FakeBenchling) -> InsightsRoutes:
    routes = InsightsRoutes(fake)
    routes.responses = {
        "/api/v3/sql-dashboard/items": (
            200,
            {"items": [DASHBOARD, {**DASHBOARD, "id": "sqldash_2"}], "nextToken": "tok2"},
        ),
        "/api/v3/sql-dashboard/sqldash_1": (200, DASHBOARD),
        "/api/v3/sql-dashboard/sqldash_1/blocks/items": (200, {"items": BLOCKS}),
        "/api/v3/sql-dashboard-block/sqlblk_a": (200, BLOCKS[1]),
        "/api/v3/warehouse-custom-view/items": (
            200,
            {"items": [VIEW, {**VIEW, "id": "whview_2", "existsInWarehouse": False}]},
        ),
        "/api/v3/warehouse-custom-view/whview_1": (200, VIEW),
    }
    return routes


@pytest.fixture
async def insights_runtime(benchling_env, fake, routes):
    active = runtime_for(fake)
    await active.api.http.aclose()
    active.api.http = httpx.AsyncClient(transport=httpx.MockTransport(routes.handler))
    yield active
    await active.close()


DASHBOARD_SUMMARY = {
    "id": "sqldash_1",
    "name": "Assay overview",
    "description": "Weekly assay counts",
    "project_id": "src_project1",
    "creator_id": "ent_creator1",
    "created_at": "2026-01-02T03:04:05Z",
    "modified_at": "2026-01-03T03:04:05Z",
}


async def test_list_dashboards_filters_and_page(insights_runtime, routes, fake):
    page = await insights.list_dashboards(
        insights_runtime.api,
        name=" Assay overview ",
        creator=["ent_creator1", "ent_creator2"],
        limit=2,
        cursor="tok1",
    )
    request = routes.requests[-1]
    assert dict(request.url.params) == {
        "pageSize": "2",
        "nextToken": "tok1",
        "name.anyOf": "Assay overview",
        "creator.anyOf": "ent_creator1,ent_creator2",
    }
    assert request.headers["EARLY-ACCESS"] == "true"
    assert page["items"][0] == DASHBOARD_SUMMARY
    assert page["items"][1]["id"] == "sqldash_2"
    routes.responses["/api/v3/sql-dashboard/items"] = (
        200,
        {"items": [{"id": "sqldash_3", "project": None, "creator": "ent_plain"}]},
    )
    bare = (await insights.list_dashboards(insights_runtime.api))["items"][0]
    assert bare["project_id"] is None and bare["creator_id"] is None
    assert page["next_token"] == "tok2"
    assert page["routing"] == {
        "api_version": 3,
        "path": "/sql-dashboard/items",
        "server_side": ["name", "creator"],
        "client_side": [],
    }
    page = await insights.list_dashboards(insights_runtime.api)
    assert dict(routes.requests[-1].url.params) == {"pageSize": "50"}
    assert page["routing"]["server_side"] == []
    assert fake.writes() == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
        {"cursor": ""},
        {"name": "  "},
        {"name": "a,b"},
        {"creator": ["ent_ok", "bad/id"]},
        {"creator": [f"ent_{n}" for n in range(101)]},
        {"creator": "ent_not_a_list"},
    ],
)
async def test_list_dashboards_rejects_bad_input(insights_runtime, routes, kwargs):
    with pytest.raises(ValidationError):
        await insights.list_dashboards(insights_runtime.api, **kwargs)
    assert routes.requests == []


async def test_get_dashboard_orders_blocks_and_returns_sql(insights_runtime, routes):
    dashboard = await insights.get_dashboard(insights_runtime.api, " sqldash_1 ")
    assert [request.url.path for request in routes.requests] == [
        "/api/v3/sql-dashboard/sqldash_1",
        "/api/v3/sql-dashboard/sqldash_1/blocks/items",
    ]
    assert dashboard == {
        **DASHBOARD_SUMMARY,
        "blocks": [
            {
                "id": "sqlblk_a",
                "name": "First",
                "description": "d",
                "index": 0,
                "sql_query": "select 1",
            },
            {
                "id": "sqlblk_b",
                "name": "Second",
                "description": None,
                "index": 1,
                "sql_query": "select 2",
            },
            {
                "id": "sqlblk_c",
                "name": "No index",
                "description": None,
                "index": None,
                "sql_query": "select 3",
            },
        ],
        "block_count": 3,
    }


async def test_get_dashboard_missing_and_denied(insights_runtime, routes):
    with pytest.raises(NotFoundError):
        await insights.get_dashboard(insights_runtime.api, "sqldash_missing")
    routes.responses["/api/v3/sql-dashboard/sqldash_1"] = (403, {"error": {"message": "denied"}})
    with pytest.raises(AccessError):
        await insights.get_dashboard(insights_runtime.api, "sqldash_1")


async def test_get_dashboard_rejects_malformed_blocks(insights_runtime, routes):
    routes.responses["/api/v3/sql-dashboard/sqldash_1/blocks/items"] = (200, {"items": "nope"})
    with pytest.raises(UpstreamError):
        await insights.get_dashboard(insights_runtime.api, "sqldash_1")


@pytest.mark.parametrize("bad", ["", "  ", "../entry/etr_1", "a/b", "x?y=1", "a b"])
async def test_ids_cannot_change_the_path(insights_runtime, routes, bad):
    for function in (insights.get_dashboard, insights.get_block, insights.get_view):
        with pytest.raises(ValidationError):
            await function(insights_runtime.api, bad)
    assert routes.requests == []


async def test_get_block(insights_runtime):
    assert await insights.get_block(insights_runtime.api, "sqlblk_a") == {
        "id": "sqlblk_a",
        "name": "First",
        "description": "d",
        "index": 0,
        "sql_query": "select 1",
    }


async def test_list_views_page(insights_runtime, routes, fake):
    page = await insights.list_views(insights_runtime.api, limit=5)
    assert dict(routes.requests[-1].url.params) == {"pageSize": "5"}
    assert page["items"][0] == {
        "id": "whview_1",
        "name": "entity_with_creator_names",
        "description": "Entities and creators",
        "exists_in_warehouse": True,
        "creator_id": "ent_creator1",
        "created_at": "2026-02-01T00:00:00Z",
        "modified_at": None,
    }
    assert page["items"][1]["exists_in_warehouse"] is False
    assert page["next_token"] is None
    assert page["routing"]["path"] == "/warehouse-custom-view/items"
    with pytest.raises(ValidationError):
        await insights.list_views(insights_runtime.api, cursor="")
    assert fake.writes() == []


async def test_list_rejects_oversized_page(insights_runtime, routes):
    routes.responses["/api/v3/warehouse-custom-view/items"] = (
        200,
        {"items": [VIEW, VIEW], "nextToken": None},
    )
    with pytest.raises(UpstreamError):
        await insights.list_views(insights_runtime.api, limit=1)


async def test_get_view_returns_sql_and_existence(insights_runtime):
    view = await insights.get_view(insights_runtime.api, "whview_1")
    assert view["view_query"] == VIEW["viewQuery"]
    assert view["exists_in_warehouse"] is True
    assert view["id"] == "whview_1"


def _cli(routes: InsightsRoutes, monkeypatch, fake: FakeBenchling, args: list[str]):
    def runtime(environment):
        active = runtime_for(fake, environment)
        active.api.http = httpx.AsyncClient(transport=httpx.MockTransport(routes.handler))
        return active

    monkeypatch.setattr(cli, "Runtime", runtime)
    result = CliRunner().invoke(cli.app, [*args, "--env", "sandbox"])
    return result.exit_code, json.loads(result.stdout)


@pytest.mark.parametrize(
    ("args", "key"),
    [
        (["insights", "dashboards", "list", "--name", "Assay overview"], "items"),
        (["insights", "dashboards", "get", "sqldash_1"], "blocks"),
        (["insights", "blocks", "get", "sqlblk_a"], "sql_query"),
        (["insights", "views", "list"], "items"),
        (["insights", "views", "get", "whview_1"], "view_query"),
    ],
)
def test_cli_commands(benchling_env, fake, routes, monkeypatch, args, key):
    code, envelope = _cli(routes, monkeypatch, fake, args)
    assert code == 0, envelope
    assert envelope["ok"] is True
    assert key in envelope["data"]


def test_cli_bad_id_is_a_validation_error(benchling_env, fake, routes, monkeypatch):
    code, envelope = _cli(routes, monkeypatch, fake, ["insights", "views", "get", "../x"])
    assert code != 0
    assert envelope["error"]["code"] == "validation_error"


async def test_mcp_tools_match_cli(benchling_env, fake, routes, monkeypatch):
    def runtime(environment):
        active = runtime_for(fake, environment)
        active.api.http = httpx.AsyncClient(transport=httpx.MockTransport(routes.handler))
        return active

    monkeypatch.setattr(cli, "Runtime", runtime)
    pool = RuntimePool(runtimes={"sandbox": runtime("sandbox")})
    server = build_mcp_server(pool)
    try:
        async with Client(server._mcp_server) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            for name in (
                "insights_dashboards_list",
                "insights_dashboards_get",
                "insights_blocks_get",
                "insights_views_list",
                "insights_views_get",
            ):
                assert tools[name].annotations is not None
                assert tools[name].annotations.readOnlyHint is True
            calls = [
                ("insights_dashboards_list", ["insights", "dashboards", "list"], {"limit": 2}),
                (
                    "insights_dashboards_get",
                    ["insights", "dashboards", "get", "sqldash_1"],
                    {"dashboard_id": "sqldash_1"},
                ),
                (
                    "insights_blocks_get",
                    ["insights", "blocks", "get", "sqlblk_a"],
                    {"block_id": "sqlblk_a"},
                ),
                ("insights_views_list", ["insights", "views", "list"], {}),
                (
                    "insights_views_get",
                    ["insights", "views", "get", "whview_1"],
                    {"view_id": "whview_1"},
                ),
            ]
            for tool, argv, arguments in calls:
                result = await client.call_tool(tool, {"env": "sandbox", **arguments})
                assert result.isError is False, result
                cli_args = list(argv)
                if "limit" in arguments:
                    cli_args += ["--limit", str(arguments["limit"])]
                code, envelope = await asyncio.to_thread(_cli, routes, monkeypatch, fake, cli_args)
                assert code == 0
                assert result.structuredContent == envelope
    finally:
        await pool.close()


async def test_get_rejects_object_reply_without_id(insights_runtime, routes):
    routes.responses["/api/v3/sql-dashboard/sqldash_1"] = (200, {})
    with pytest.raises(UpstreamError, match="without an id"):
        await insights.get_dashboard(insights_runtime.api, "sqldash_1")
    routes.responses["/api/v3/sql-dashboard-block/sqlblk_a"] = (200, {"name": "no id"})
    with pytest.raises(UpstreamError, match="without an id"):
        await insights.get_block(insights_runtime.api, "sqlblk_a")
    routes.responses["/api/v3/warehouse-custom-view/whview_1"] = (200, {"id": ""})
    with pytest.raises(UpstreamError, match="without an id"):
        await insights.get_view(insights_runtime.api, "whview_1")


async def test_get_dashboard_refuses_paged_blocks(insights_runtime, routes):
    routes.responses["/api/v3/sql-dashboard/sqldash_1/blocks/items"] = (
        200,
        {"items": BLOCKS, "nextToken": "more"},
    )
    with pytest.raises(UpstreamError, match="paged the dashboard blocks"):
        await insights.get_dashboard(insights_runtime.api, "sqldash_1")
    routes.responses["/api/v3/sql-dashboard/sqldash_1/blocks/items"] = (
        200,
        {"items": [], "nextToken": ""},
    )
    result = await insights.get_dashboard(insights_runtime.api, "sqldash_1")
    assert result["block_count"] == 0


async def test_get_dashboard_reports_denied_blocks(insights_runtime, routes):
    routes.responses["/api/v3/sql-dashboard/sqldash_1/blocks/items"] = (
        403,
        {"error": {"message": "denied"}},
    )
    with pytest.raises(AccessError):
        await insights.get_dashboard(insights_runtime.api, "sqldash_1")


async def test_insights_reads_use_get_and_preserve_view_metadata(insights_runtime, routes):
    updated_view = {**VIEW, "modifiedAt": "2026-02-02T03:04:05+00:00"}
    routes.responses["/api/v3/warehouse-custom-view/items"] = (200, {"items": [updated_view]})
    routes.responses["/api/v3/warehouse-custom-view/whview_1"] = (200, updated_view)

    await insights.list_dashboards(insights_runtime.api)
    await insights.get_dashboard(insights_runtime.api, "sqldash_1")
    await insights.get_block(insights_runtime.api, "sqlblk_a")
    views_page = await insights.list_views(insights_runtime.api)
    view = await insights.get_view(insights_runtime.api, "whview_1")

    assert [req.method for req in routes.requests] == ["GET"] * 6
    assert views_page["items"][0]["modified_at"] == "2026-02-02T03:04:05Z"
    assert views_page["routing"] == {
        "api_version": 3,
        "path": "/warehouse-custom-view/items",
        "server_side": [],
        "client_side": [],
    }
    assert view["modified_at"] == "2026-02-02T03:04:05Z"


def _limit_outcome(reply_body: dict[str, Any] | None) -> tuple[bool, Any]:
    if reply_body is None or not reply_body["ok"]:
        return False, None
    return True, len(reply_body["data"]["items"])


@pytest.mark.parametrize("command", ["dashboards", "views"])
@pytest.mark.parametrize(
    ("cli_text", "mcp_value"),
    [
        ("2", 2),
        ("1_0", "1_0"),
        ("+2", "+2"),
        ("true", True),
        ("2.0", 2.0),
        ("2.0", "2.0"),
        ("0", 0),
        ("101", 101),
    ],
)
async def test_mcp_limit_accepts_what_the_cli_accepts(
    insights_runtime, routes, monkeypatch, command: str, cli_text: str, mcp_value: object
) -> None:
    monkeypatch.setattr(cli, "Runtime", lambda environment: insights_runtime)
    pool = RuntimePool(runtimes={"sandbox": insights_runtime})
    # The CLI starts its own event loop, so it runs outside this test's loop.
    printed = await asyncio.to_thread(
        CliRunner().invoke,
        cli.app,
        ["insights", command, "list", "--limit", cli_text, "--env", "sandbox"],
    )
    async with Client(build_mcp_server(pool)._mcp_server) as client:
        reply = await client.call_tool(
            f"insights_{command}_list", {"env": "sandbox", "limit": mcp_value}
        )
    cli_outcome = _limit_outcome(json.loads(printed.stdout))
    assert _limit_outcome(reply.structuredContent) == cli_outcome


async def test_mcp_insights_list_limit_schemas_say_integer() -> None:
    pool = RuntimePool(runtimes={})
    tools = {tool.name: tool for tool in await build_mcp_server(pool).list_tools()}
    await pool.close()
    for tool in ("insights_dashboards_list", "insights_views_list"):
        assert tools[tool].inputSchema["properties"]["limit"]["type"] == "integer", tool
