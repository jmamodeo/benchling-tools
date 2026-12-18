from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from fake_benchling import TENANT, FakeBenchling
from mcp.shared.memory import create_connected_server_and_client_session as Client

from benchling_tools.api import BenchlingAPI
from benchling_tools.auth import AuthManager
from benchling_tools.mcp_server import build_mcp_server
from benchling_tools.models import Environment
from benchling_tools.redact import clear_registered_secrets
from benchling_tools.runtime import Runtime

SANDBOX_SECRET = "sandbox-client-secret"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCHLING_TOOLS_HOME", str(tmp_path / "app"))
    for key in ("BENCHLING_TENANT_URL", "BENCHLING_CLIENT_ID", "BENCHLING_CLIENT_SECRET"):
        monkeypatch.delenv(key, raising=False)
    clear_registered_secrets()
    yield
    clear_registered_secrets()


@pytest.fixture
def benchling_env(monkeypatch) -> None:
    monkeypatch.setenv("BENCHLING_TENANT_URL", TENANT)
    monkeypatch.setenv("BENCHLING_CLIENT_ID", "client")
    monkeypatch.setenv("BENCHLING_CLIENT_SECRET", SANDBOX_SECRET)


def make_environment() -> Environment:
    return Environment(tenant_url="https://tenant.benchling.com", client_id="client")


def token_client() -> httpx.Client:
    def token(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"access_token": "mock-access-token", "token_type": "Bearer", "expires_in": 900},
        )

    return httpx.Client(transport=httpx.MockTransport(token))


def make_api(handler, *, environment: Environment | None = None) -> BenchlingAPI:
    auth = AuthManager(SANDBOX_SECRET, http=token_client())
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return BenchlingAPI(environment or make_environment(), auth, http=client, max_read_attempts=1)


@pytest.fixture
def fake() -> FakeBenchling:
    return FakeBenchling()


def runtime_for(fake: FakeBenchling) -> Runtime:
    return Runtime(
        auth_http=token_client(),
        async_http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
        download_transport=httpx.MockTransport(fake.handler),
    )


@pytest_asyncio.fixture
async def runtime(benchling_env, fake):
    active = runtime_for(fake)
    yield active
    await active.close()


class Session:
    """Keep anyio cancel scopes inside each request rather than across fixture boundaries."""

    def __init__(self, server) -> None:
        self.server = server

    async def call_tool(self, name, arguments):
        async with Client(self.server._mcp_server) as active:
            return await active.call_tool(name, arguments)

    async def list_tools(self):
        async with Client(self.server._mcp_server) as active:
            return await active.list_tools()


@pytest.fixture
def client(runtime):
    return Session(build_mcp_server(runtime))


async def call(client, tool_name, **arguments):
    result = await client.call_tool(tool_name, arguments)
    assert result.isError is False, result
    payload = result.structuredContent
    assert set(payload) == {"schema_version", "ok", "data", "error", "meta"}
    return payload


@pytest.fixture
def invoke(client):
    async def invoke_tool(tool_name, **arguments):
        return await call(client, tool_name, **arguments)

    return invoke_tool
