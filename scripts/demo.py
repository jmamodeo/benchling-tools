"""Run the MCP preview/apply workflow offline: uv run python scripts/demo.py."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session as Client

from benchling_tools.mcp_server import build_mcp_server
from benchling_tools.runtime import Runtime

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from fake_benchling import ENTRY_ID, TABLE_PART, TENANT, FakeBenchling


async def call(client: ClientSession, name: str, arguments: dict, *fields: str) -> dict:
    """Show the actual request and selected fields of the structured response."""
    print(f"> {name} {json.dumps(arguments, indent=2)}")
    result = await client.call_tool(name, arguments)
    if result.isError or not result.structuredContent:
        raise RuntimeError(result.content)
    payload = result.structuredContent
    if payload["ok"]:
        data = payload["data"]
        if name == "changes_apply":
            data = {"journal": {"status": data["journal"]["status"]}}
        elif fields:
            data = {key: data[key] for key in fields}
        shown = {"ok": True, "data": data}
    else:
        shown = {"ok": False, "error": payload["error"]}
    print(json.dumps(shown, indent=2), end="\n\n")
    return shown


async def demo(client: ClientSession, fake: FakeBenchling) -> None:
    print("# 1. Read an entry (responses trimmed for readability)\n")
    await call(client, "entry_inspect", {"reference": ENTRY_ID}, "version_id", "project_id")
    print("# 2. Preview two changes against the same entry version\n")
    plans = []
    for value in ("1.25", "1.50"):
        plan = await call(
            client,
            "changes_plan",
            {
                "entry": ENTRY_ID,
                "family": "table",
                "spec": {
                    "operation": "set_cells",
                    "table_part_id": TABLE_PART,
                    "updates": [{"row": 0, "column": 1, "value": value}],
                },
            },
            "id",
            "preconditions",
            "warnings",
        )
        plans.append({"plan_id": plan["data"]["id"]})
    print(f"remote writes so far: {len(fake.writes())}\n")
    print("# 3. Apply only the approved first preview\n")
    await call(client, "changes_apply", plans[0])
    print("# 4. The second preview is stale\n")
    await call(client, "changes_apply", plans[1])
    print("# 5. The first plan cannot be applied twice\n")
    await call(client, "changes_apply", plans[0])
    print(f"remote writes in total: {len(fake.writes())}")


async def main() -> None:
    fake = FakeBenchling()
    token = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"access_token": "fixture-token", "expires_in": 900})
    )
    with (
        TemporaryDirectory() as home,
        patch.dict(
            os.environ,
            BENCHLING_TOOLS_HOME=home,
            BENCHLING_TENANT_URL=TENANT,
            BENCHLING_CLIENT_ID="fixture-client",
            BENCHLING_CLIENT_SECRET="fixture-secret",
        ),
        httpx.Client(transport=token) as auth,
    ):
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as api:
            runtime = Runtime(async_http=api, auth_http=auth)
            async with Client(build_mcp_server(runtime)._mcp_server) as client:
                await demo(client, fake)


if __name__ == "__main__":
    asyncio.run(main())
