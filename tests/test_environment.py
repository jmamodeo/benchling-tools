from __future__ import annotations

import json
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import SANDBOX_SECRET, Session, call
from fake_benchling import ENTRY_ID

from benchling_tools.auth import AuthManager
from benchling_tools.config import application_home
from benchling_tools.errors import AuthenticationError
from benchling_tools.mcp_server import build_mcp_server
from benchling_tools.models import Environment
from benchling_tools.tls import verified_context

SECRET = "sensitive-test-secret"
REQUIRED = ["BENCHLING_TENANT_URL", "BENCHLING_CLIENT_ID", "BENCHLING_CLIENT_SECRET"]


async def test_unconfigured_server_starts_and_ignores_legacy_state():
    home = application_home()
    home.mkdir()
    legacy = home / "environments.json"
    legacy.write_text("not valid JSON")
    client = Session(build_mcp_server())
    assert (await client.list_tools()).tools
    status = await call(client, "auth_status")
    assert status["data"] == {"configured": False, "missing": REQUIRED}
    for tool, args in (("doctor", {}), ("entry_get", {"reference": ENTRY_ID})):
        result = await call(client, tool, **args)
        assert result["error"]["details"]["missing"] == REQUIRED
        assert result["error"]["code"] == "authentication_error"
    assert legacy.read_text() == "not valid JSON"


@pytest.mark.parametrize("missing", REQUIRED)
async def test_missing_config_names_only_the_missing_variable(benchling_env, monkeypatch, missing):
    monkeypatch.setenv(missing, "  ")
    client = Session(build_mcp_server())
    status = await call(client, "auth_status", check=True)
    assert status["data"]["missing"] == [missing]
    for tool, args in (("doctor", {}), ("changes_apply", {"plan_id": "a" * 32})):
        result = await call(client, tool, **args)
        assert missing in result["error"]["message"]
        assert result["error"]["details"] == {"missing": [missing]}
        assert SANDBOX_SECRET not in json.dumps(result)


@pytest.mark.parametrize(
    "url", ["http://example.invalid", "https://bad:input@example.invalid", "example.invalid/path"]
)
async def test_invalid_url_never_echoes_input(benchling_env, monkeypatch, url):
    monkeypatch.setenv("BENCHLING_TENANT_URL", url)
    client = Session(build_mcp_server())
    for tool in ("auth_status", "doctor"):
        result = await call(client, tool)
        assert "BENCHLING_TENANT_URL" in result["error"]["message"]
        assert "example.invalid" not in json.dumps(result)


async def test_status_checks_only_on_request(invoke, fake):
    status = (await invoke("auth_status"))["data"]
    assert status["configured"] and not status["access_token_cached"]
    verified = (await invoke("auth_status", check=True))["data"]
    assert verified["token_check"]["ok"] and verified["access_token_cached"]
    assert fake.calls == []
    assert SANDBOX_SECRET not in json.dumps(verified)


async def test_redaction_covers_success_errors_and_logging(
    benchling_env, monkeypatch, client, runtime, caplog
):
    async def resolve(reference):
        if reference == "fail":
            raise AuthenticationError(SANDBOX_SECRET, details={"token": "mock-access-token"})
        return {"description": SANDBOX_SECRET, "note": "mock-access-token"}

    monkeypatch.setattr(runtime.service, "resolve_entry", resolve)
    await call(client, "auth_status", check=True)
    for reference in (ENTRY_ID, "fail"):
        result = await client.call_tool("entry_resolve", {"reference": reference})
        text = result.model_dump_json()
        assert "[redacted]" in text
        for value in (SANDBOX_SECRET, "mock-access-token"):
            assert value not in text and value not in caplog.text


def test_tls_verification_remains_enabled():
    context = verified_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_app_tokens_cached_renewed_and_not_persisted(tmp_path):
    environment = Environment(
        tenant_url="https://your-tenant.benchling.com/",
        client_id="test-client",
    )
    count = 0

    def handler(request):
        nonlocal count
        count += 1
        assert str(request.url) == "https://your-tenant.benchling.com/oauth/token"
        assert parse_qs(request.content.decode()) == {
            "grant_type": ["client_credentials"],
            "client_id": ["test-client"],
            "client_secret": [SECRET],
        }
        return httpx.Response(
            200,
            json={
                "access_token": f"memory-only-access-token-{count}",
                "token_type": "bearer",
                "expires_in": 900,
            },
        )

    auth = AuthManager(SECRET, http=httpx.Client(transport=httpx.MockTransport(handler)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert (
            list(pool.map(lambda _: auth.headers(environment), range(2)))
            == [{"Authorization": "Bearer memory-only-access-token-1"}] * 2
        )
    assert count == 1
    bundle = auth._app_tokens[(environment.base_url, environment.client_id)]
    bundle.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert auth.headers(environment) == {"Authorization": "Bearer memory-only-access-token-2"}
    assert auth.status(environment)["access_token_cached"] is True
    assert not (tmp_path / "token").exists()


def test_token_error_cannot_echo_secret():
    environment = Environment(
        tenant_url="https://your-tenant.benchling.com/",
        client_id="test-client",
    )
    auth = AuthManager(
        SECRET,
        http=httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(401, json={"error": SECRET, "client_secret": SECRET})
            )
        ),
    )
    with pytest.raises(AuthenticationError) as caught:
        auth.headers(environment)
    assert caught.value.message == (
        "Benchling at https://your-tenant.benchling.com rejected the client ID or secret."
    )
    assert caught.value.details == {
        "tenant_url": "https://your-tenant.benchling.com",
        "status": 401,
    }
    assert SECRET not in json.dumps(caught.value.details)
