"""Tests for Benchling Warehouse credentials and read-only SQL queries."""

from __future__ import annotations

import asyncio
import json
import stat
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from conftest import SANDBOX_SECRET, configure_env
from fake_benchling import FakeBenchling
from mcp.shared.memory import create_connected_server_and_client_session as Client
from typer.testing import CliRunner

from benchling_tools import cli
from benchling_tools.credentials import login as oauth_login
from benchling_tools.credentials import logout as oauth_logout
from benchling_tools.environment import EnvironmentConfigStore
from benchling_tools.errors import (
    AuthenticationError,
    UnsupportedError,
    UpstreamError,
    ValidationError,
)
from benchling_tools.keychain import Keychain, warehouse_keychain
from benchling_tools.mcp_server import build_mcp_server
from benchling_tools.models import WarehouseConfig
from benchling_tools.runtime import RuntimePool
from benchling_tools.warehouse import (
    execute_warehouse_query,
    validate_read_only_sql,
    warehouse_login,
    warehouse_logout,
)

WH_HOST = "postgres-warehouse.example.benchling.com"
WH_USER = "wh_reader"
WH_PASS = "warehouse-test-secret-value"


class FakeCursor:
    """In-memory DB-API cursor double for unit tests."""

    def __init__(
        self,
        *,
        description: list[tuple[str]] | None = None,
        rows: list[tuple[Any, ...]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.description = description
        self._rows = list(rows or [])
        self._error = error
        self.executed: list[str] = []
        self.fetchmany_sizes: list[int] = []

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str) -> None:
        self.executed.append(sql)
        if self._error is not None and not sql.startswith(("BEGIN ", "SET LOCAL ")):
            raise self._error

    def fetchone(self) -> tuple[Any, ...] | None:
        return (1,)

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        self.fetchmany_sizes.append(size)
        return self._rows[:size]


class FakeConnection:
    """In-memory DB-API connection double recording connect kwargs and SQL."""

    def __init__(self, cursor: FakeCursor | None = None) -> None:
        self.cursor_obj = cursor or FakeCursor(description=[("ok",)], rows=[(1,)])
        self.rolled_back = False
        self.closed = False

    def cursor(self) -> FakeCursor:
        return self.cursor_obj

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


def _make_connector(
    connection: FakeConnection | None = None,
    *,
    error: Exception | None = None,
) -> tuple[list[dict[str, Any]], Any]:
    captured: list[dict[str, Any]] = []

    def connect(**kwargs: Any) -> FakeConnection:
        captured.append(kwargs)
        if error is not None:
            raise error
        return connection or FakeConnection()

    return captured, connect


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("SELECT 1", "SELECT 1"),
        ("  select id, name from entry$raw limit 5;  ", "select id, name from entry$raw limit 5"),
        (
            "WITH recent AS (SELECT id FROM entry$raw) SELECT * FROM recent;",
            "WITH recent AS (SELECT id FROM entry$raw) SELECT * FROM recent",
        ),
        (
            "-- header comment\nSELECT 'DROP TABLE x; DELETE FROM y'",
            "-- header comment\nSELECT 'DROP TABLE x; DELETE FROM y'",
        ),
        ("/* outer /* nested */ comment */ SELECT 1", "/* outer /* nested */ comment */ SELECT 1"),
        ('SELECT "delete", "update" FROM "insert"', 'SELECT "delete", "update" FROM "insert"'),
        ("SELECT $$DROP TABLE users;$$ AS note", "SELECT $$DROP TABLE users;$$ AS note"),
        ("SELECT $tag$DELETE FROM x;$tag$ AS note", "SELECT $tag$DELETE FROM x;$tag$ AS note"),
        (r"SELECT E'it\'s; DROP TABLE x' AS note", r"SELECT E'it\'s; DROP TABLE x' AS note"),
        ("SELECT 'O''Brien' AS name", "SELECT 'O''Brien' AS name"),
    ],
)
def test_validate_read_only_sql_accepts_single_select_or_with(raw: str, expected: str) -> None:
    assert validate_read_only_sql(raw) == expected


@pytest.mark.parametrize(
    "bad_sql",
    [
        "",
        "   ",
        "-- only a comment",
        ";",
        "SELECT 1; SELECT 2",
        "SELECT 1; DROP TABLE entries;",
        "INSERT INTO t VALUES (1)",
        "UPDATE t SET a = 1",
        "DELETE FROM t",
        "DROP TABLE t",
        "ALTER TABLE t ADD COLUMN x INT",
        "CREATE TABLE t (id INT)",
        "TRUNCATE t",
        "COPY t TO STDOUT",
        "SET statement_timeout = 0",
        "BEGIN; SELECT 1",
        "WITH gone AS (DELETE FROM t RETURNING id) SELECT * FROM gone",
        "SELECT * INTO temp_t FROM t",
        "SELECT 'unclosed",
        "SELECT E'unclosed\\",
        'SELECT "unclosed',
        "SELECT $$unclosed",
        "/* unclosed comment SELECT 1",
        "SELECT 1\x00",
    ],
)
def test_validate_read_only_sql_rejects_unsafe_statements(bad_sql: str) -> None:
    with pytest.raises(ValidationError):
        validate_read_only_sql(bad_sql)


@pytest.mark.parametrize(
    "bad_sql",
    [
        "SELECT 1 -- comment\r; DROP TABLE t",
        "SELECT 1 -- comment\rDROP TABLE t",
        "SELECT set_config('default_transaction_read_only', 'off', false) -- x\r; "
        "COMMIT; CREATE TABLE t (a int)",
        "SELECT 1 -- comment\r;\rCOMMIT; DELETE FROM t",
    ],
)
def test_validate_read_only_sql_treats_carriage_return_as_comment_end(bad_sql: str) -> None:
    # PostgreSQL ends a "--" comment at CR as well as LF, so text after a bare CR
    # is executed and must be checked like any other statement.
    with pytest.raises(ValidationError):
        validate_read_only_sql(bad_sql)


def test_warehouse_connection_disables_gss_encryption() -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    EnvironmentConfigStore().set_warehouse("dev", WarehouseConfig(host=WH_HOST, username=WH_USER))
    warehouse_keychain().set("dev", WH_PASS)
    captured, connector = _make_connector()
    execute_warehouse_query(
        EnvironmentConfigStore().resolve("dev"), sql="SELECT 1", connector=connector
    )
    assert captured[0]["gssencmode"] == "disable"
    assert captured[0]["sslmode"] in {"verify-ca", "verify-full"}


@pytest.mark.parametrize("bad_mode", ["disable", "allow", "prefer", "require"])
def test_warehouse_config_rejects_weak_sslmode(bad_mode: str) -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    with pytest.raises(ValidationError) as caught:
        warehouse_login(
            EnvironmentConfigStore(),
            name="dev",
            host=WH_HOST,
            username=WH_USER,
            password=WH_PASS,
            sslmode=bad_mode,
            connector=lambda **kw: FakeConnection(),
        )
    assert caught.value.details["field"] == "sslmode"


@pytest.mark.parametrize(
    "bad_host",
    [
        "",
        "https://postgres-warehouse.example.benchling.com",
        "user@postgres-warehouse.example.benchling.com",
        "postgres-warehouse.example.benchling.com/warehouse",
        "host with spaces",
    ],
)
def test_warehouse_config_rejects_invalid_host(bad_host: str) -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    with pytest.raises(ValidationError) as caught:
        warehouse_login(
            EnvironmentConfigStore(),
            name="dev",
            host=bad_host,
            username=WH_USER,
            password=WH_PASS,
            connector=lambda **kw: FakeConnection(),
        )
    assert caught.value.details["field"] == "host"


def test_warehouse_login_saves_to_keychain_and_environments_json(monkeypatch) -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    conn = FakeConnection()
    captured, connector = _make_connector(conn)
    monkeypatch.setattr(
        "benchling_tools.warehouse._load_psycopg",
        lambda: type("Psycopg", (), {"connect": staticmethod(connector)})(),
    )

    result = CliRunner().invoke(
        cli.app,
        [
            "warehouse",
            "login",
            "--env",
            "dev",
            "--host",
            WH_HOST,
            "--username",
            WH_USER,
            "--sslmode",
            "verify-full",
            "--password-stdin",
        ],
        input=WH_PASS + "\n",
    )
    assert result.exit_code == 0, result.stdout
    assert WH_PASS not in result.stdout
    assert WH_PASS not in result.stderr
    envelope = json.loads(result.stdout)
    assert envelope["ok"] is True
    assert envelope["data"] == {
        "env": "dev",
        "host": WH_HOST,
        "port": 5432,
        "database": "warehouse",
        "username": WH_USER,
        "sslmode": "verify-full",
        "credential_source": "keyring",
        "saved": True,
    }

    store = EnvironmentConfigStore()
    raw = store.environments_path.read_text(encoding="utf-8")
    assert WH_PASS not in raw
    assert stat.S_IMODE(store.environments_path.stat().st_mode) == 0o600
    assert warehouse_keychain().get("dev") == WH_PASS
    assert Keychain().get("dev") == SANDBOX_SECRET

    assert len(captured) == 1
    assert captured[0]["sslmode"] == "verify-full"
    assert "default_transaction_read_only=on" in captured[0]["options"]
    assert conn.cursor_obj.executed[0] == "BEGIN TRANSACTION READ ONLY"
    assert "SELECT 1" in conn.cursor_obj.executed
    assert conn.rolled_back is True
    assert conn.closed is True


def test_warehouse_login_failure_saves_nothing_and_redacts_password() -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    _, connector = _make_connector(
        error=RuntimeError(f"password authentication failed for password {WH_PASS}")
    )
    with pytest.raises(AuthenticationError) as caught:
        warehouse_login(
            EnvironmentConfigStore(),
            name="dev",
            host=WH_HOST,
            username=WH_USER,
            password=WH_PASS,
            connector=connector,
        )
    assert WH_PASS not in caught.value.message
    assert warehouse_keychain().get("dev") is None
    assert EnvironmentConfigStore().resolve("dev").warehouse is None


def test_warehouse_login_rolls_back_when_saving_file_fails(monkeypatch) -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    _, connector = _make_connector()
    monkeypatch.setattr(
        EnvironmentConfigStore,
        "set_warehouse",
        lambda self, name, wh: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(AuthenticationError):
        warehouse_login(
            EnvironmentConfigStore(),
            name="dev",
            host=WH_HOST,
            username=WH_USER,
            password=WH_PASS,
            connector=connector,
        )
    assert warehouse_keychain().get("dev") is None
    assert EnvironmentConfigStore().resolve("dev").warehouse is None


def test_warehouse_logout_and_auth_status_and_oauth_preservation() -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    _, connector = _make_connector()
    warehouse_login(
        EnvironmentConfigStore(),
        name="dev",
        host=WH_HOST,
        username=WH_USER,
        password=WH_PASS,
        connector=connector,
    )

    # auth status shows warehouse metadata without leaking password
    status_res = CliRunner().invoke(cli.app, ["auth", "status", "--env", "dev"])
    assert status_res.exit_code == 0, status_res.stdout
    assert WH_PASS not in status_res.stdout
    row = json.loads(status_res.stdout)["data"]["environments"]["dev"]
    assert row["warehouse_configured"] is True
    assert row["warehouse"]["host"] == WH_HOST
    assert row["warehouse"]["password_present"] is True

    # Re-running OAuth login preserves warehouse config
    import httpx

    fake = FakeBenchling()
    oauth_login(
        EnvironmentConfigStore(),
        Keychain(),
        name="dev",
        tenant_url="https://your-tenant.benchling.com",
        client_id="client-2",
        secret="new-oauth-secret",
        http=httpx.Client(transport=httpx.MockTransport(fake.handler)),
    )
    assert EnvironmentConfigStore().resolve("dev").warehouse is not None

    # warehouse logout removes only warehouse settings & password
    out_res = CliRunner().invoke(cli.app, ["warehouse", "logout", "--env", "dev"])
    assert out_res.exit_code == 0, out_res.stdout
    assert warehouse_keychain().get("dev") is None
    assert EnvironmentConfigStore().resolve("dev").warehouse is None
    assert Keychain().get("dev") == "new-oauth-secret"

    # Logging out again fails cleanly
    with pytest.raises(ValidationError):
        warehouse_logout(EnvironmentConfigStore(), name="dev")


def test_auth_logout_also_removes_warehouse_password() -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    _, connector = _make_connector()
    warehouse_login(
        EnvironmentConfigStore(),
        name="dev",
        host=WH_HOST,
        username=WH_USER,
        password=WH_PASS,
        connector=connector,
    )
    oauth_logout(EnvironmentConfigStore(), Keychain(), "dev")
    assert Keychain().get("dev") is None
    assert warehouse_keychain().get("dev") is None


def test_warehouse_query_json_csv_truncation_and_types() -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    store = EnvironmentConfigStore()
    store.set_warehouse(
        "dev",
        WarehouseConfig(host=WH_HOST, username=WH_USER, sslmode="verify-ca"),
    )
    warehouse_keychain().set("dev", WH_PASS)
    env = store.resolve("dev")

    uid = UUID("12345678-1234-5678-1234-567812345678")
    cursor = FakeCursor(
        description=[
            ("id",),
            ("id",),
            ("amount",),
            ("created",),
            ("day",),
            ("at",),
            ("uid",),
            ("raw",),
            ("meta",),
            ("empty",),
        ],
        rows=[
            (
                "r1",
                "r1_dup",
                Decimal("12.34"),
                datetime(2026, 12, 18, 12, 0, tzinfo=UTC),
                date(2026, 12, 18),
                time(12, 30),
                uid,
                b"abc",
                {"k": Decimal("1.5")},
                None,
            ),
            ("r2", "r2_dup", Decimal("5"), None, None, None, None, None, [1, 2], None),
            ("r3", "r3_dup", Decimal("6"), None, None, None, None, None, None, None),
        ],
    )
    conn = FakeConnection(cursor)
    captured, connector = _make_connector(conn)

    data = execute_warehouse_query(
        env,
        sql="SELECT * FROM entry$raw;",
        output_format="json",
        limit=2,
        timeout_seconds=10,
        connector=connector,
    )
    assert data["format"] == "json"
    assert data["row_count"] == 2
    assert data["truncated"] is True
    assert data["limit"] == 2
    assert data["timeout_seconds"] == 10
    assert data["rows"][0]["id"] == "r1"
    assert data["rows"][0]["id_2"] == "r1_dup"
    assert data["rows"][0]["amount"] == "12.34"
    assert data["rows"][0]["created"] == "2026-12-18T12:00:00+00:00"
    assert data["rows"][0]["day"] == "2026-12-18"
    assert data["rows"][0]["at"] == "12:30:00"
    assert data["rows"][0]["uid"] == str(uid)
    assert data["rows"][0]["raw"] == "YWJj"
    assert data["rows"][0]["meta"] == {"k": "1.5"}
    assert data["rows"][0]["empty"] is None
    assert cursor.fetchmany_sizes == [3]
    assert captured[0]["sslmode"] == "verify-ca"
    assert "statement_timeout=10000" in captured[0]["options"]
    assert conn.rolled_back is True
    assert conn.closed is True

    # CSV format, not truncated
    cursor_csv = FakeCursor(
        description=[("id",), ("meta",), ("empty",)],
        rows=[("r1", {"a": 1}, None)],
    )
    csv_data = execute_warehouse_query(
        env,
        sql="SELECT id, meta, empty FROM entry$raw",
        output_format="csv",
        limit=5,
        connector=_make_connector(FakeConnection(cursor_csv))[1],
    )
    assert csv_data["format"] == "csv"
    assert csv_data["truncated"] is False
    assert csv_data["row_count"] == 1
    assert csv_data["csv"] == 'id,meta,empty\nr1,"{""a"":1}",\n'


def test_warehouse_query_missing_config_password_and_driver(monkeypatch) -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    store = EnvironmentConfigStore()
    env = store.resolve("dev")
    with pytest.raises(AuthenticationError, match="not configured"):
        execute_warehouse_query(env, sql="SELECT 1")

    store.set_warehouse("dev", WarehouseConfig(host=WH_HOST, username=WH_USER))
    env = store.resolve("dev")
    with pytest.raises(AuthenticationError, match="No warehouse password"):
        execute_warehouse_query(env, sql="SELECT 1")

    warehouse_keychain().set("dev", WH_PASS)
    monkeypatch.setattr(
        "benchling_tools.warehouse.importlib.import_module",
        lambda name: (_ for _ in ()).throw(ModuleNotFoundError("No module named 'psycopg'")),
    )
    with pytest.raises(UnsupportedError, match=r"benchling-tools\[warehouse\]"):
        execute_warehouse_query(env, sql="SELECT 1")


def test_warehouse_query_sslrootcert_validation(tmp_path) -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    store = EnvironmentConfigStore()
    missing = str(tmp_path / "missing.pem")
    store.set_warehouse(
        "dev",
        WarehouseConfig(host=WH_HOST, username=WH_USER, sslrootcert=missing),
    )
    warehouse_keychain().set("dev", WH_PASS)
    with pytest.raises(ValidationError, match="sslrootcert"):
        execute_warehouse_query(
            store.resolve("dev"), sql="SELECT 1", connector=lambda **kw: FakeConnection()
        )

    cert = tmp_path / "root.crt"
    cert.write_text("dummy-cert", encoding="utf-8")
    store.set_warehouse(
        "dev",
        WarehouseConfig(host=WH_HOST, username=WH_USER, sslrootcert=str(cert)),
    )
    captured, connector = _make_connector()
    execute_warehouse_query(store.resolve("dev"), sql="SELECT 1", connector=connector)
    assert captured[0]["sslrootcert"] == str(cert)


def test_warehouse_query_cli_sql_file_and_errors(tmp_path, monkeypatch) -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    EnvironmentConfigStore().set_warehouse("dev", WarehouseConfig(host=WH_HOST, username=WH_USER))
    warehouse_keychain().set("dev", WH_PASS)

    sql_path = tmp_path / "query.sql"
    sql_path.write_text("SELECT 42 AS answer;", encoding="utf-8")

    cursor = FakeCursor(description=[("answer",)], rows=[(42,)])
    _, connector = _make_connector(FakeConnection(cursor))
    monkeypatch.setattr(
        "benchling_tools.warehouse._load_psycopg",
        lambda: type("Psycopg", (), {"connect": staticmethod(connector)})(),
    )

    res = CliRunner().invoke(
        cli.app, ["warehouse", "query", "--sql-file", str(sql_path), "--env", "dev"]
    )
    assert res.exit_code == 0, res.stdout
    body = json.loads(res.stdout)
    assert body["ok"] is True
    assert body["data"]["rows"] == [{"answer": 42}]

    # Both --sql and --sql-file rejected
    both = CliRunner().invoke(
        cli.app,
        ["warehouse", "query", "--sql", "SELECT 1", "--sql-file", str(sql_path), "--env", "dev"],
    )
    assert both.exit_code == 2

    # Neither --sql nor --sql-file rejected
    neither = CliRunner().invoke(cli.app, ["warehouse", "query", "--env", "dev"])
    assert neither.exit_code == 2

    # Unreadable --sql-file rejected
    missing = CliRunner().invoke(
        cli.app,
        ["warehouse", "query", "--sql-file", str(tmp_path / "nope.sql"), "--env", "dev"],
    )
    assert missing.exit_code == 2


def test_warehouse_query_upstream_error_redacts_password() -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    EnvironmentConfigStore().set_warehouse("dev", WarehouseConfig(host=WH_HOST, username=WH_USER))
    warehouse_keychain().set("dev", WH_PASS)
    cursor = FakeCursor(error=RuntimeError(f"query failed with {WH_PASS}"))
    _, connector = _make_connector(FakeConnection(cursor))
    with pytest.raises(UpstreamError) as caught:
        execute_warehouse_query(
            EnvironmentConfigStore().resolve("dev"),
            sql="SELECT 1",
            connector=connector,
        )
    assert WH_PASS not in caught.value.message


async def test_warehouse_query_mcp_tool(monkeypatch) -> None:
    configure_env("sandbox", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    EnvironmentConfigStore().set_warehouse(
        "sandbox", WarehouseConfig(host=WH_HOST, username=WH_USER)
    )
    warehouse_keychain().set("sandbox", WH_PASS)
    cursor = FakeCursor(description=[("id",)], rows=[("etr_1",)])
    _, connector = _make_connector(FakeConnection(cursor))
    monkeypatch.setattr(
        "benchling_tools.warehouse._load_psycopg",
        lambda: type("Psycopg", (), {"connect": staticmethod(connector)})(),
    )

    server = build_mcp_server(RuntimePool())
    async with Client(server._mcp_server) as client:
        res = await client.call_tool(
            "warehouse_query",
            {"env": "sandbox", "sql": "SELECT id FROM entry$raw", "format": "json", "limit": 5},
        )
        assert res.isError is False
        assert res.structuredContent["ok"] is True
        assert res.structuredContent["data"]["rows"] == [{"id": "etr_1"}]

        missing_sql = await client.call_tool("warehouse_query", {"env": "sandbox"})
        assert missing_sql.structuredContent["ok"] is False
        assert missing_sql.structuredContent["error"]["code"] == "validation_error"


def test_warehouse_cli_login_prompts_noninteractive_and_logout_errors(
    tmp_path, monkeypatch
) -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    monkeypatch.setattr("benchling_tools.cli._prompts_available", lambda *, secret_on_stdin: False)

    # All 3 missing
    r3 = CliRunner().invoke(cli.app, ["warehouse", "login", "--env", "dev"])
    assert r3.exit_code == 2
    assert json.loads(r3.stdout)["error"]["details"]["missing_flags"] == [
        "--host",
        "--username",
        "--password-stdin",
    ]

    # 2 missing
    r2 = CliRunner().invoke(cli.app, ["warehouse", "login", "--env", "dev", "--host", WH_HOST])
    assert r2.exit_code == 2
    assert json.loads(r2.stdout)["error"]["details"]["missing_flags"] == [
        "--username",
        "--password-stdin",
    ]

    # 1 missing
    r1 = CliRunner().invoke(
        cli.app,
        ["warehouse", "login", "--env", "dev", "--host", WH_HOST, "--username", WH_USER],
    )
    assert r1.exit_code == 2
    assert json.loads(r1.stdout)["error"]["details"]["missing_flags"] == ["--password-stdin"]

    # Empty stdin password
    r_empty = CliRunner().invoke(
        cli.app,
        [
            "warehouse",
            "login",
            "--env",
            "dev",
            "--host",
            WH_HOST,
            "--username",
            WH_USER,
            "--password-stdin",
        ],
        input="   \n",
    )
    assert r_empty.exit_code == 2

    # Interactive prompt path with sslrootcert
    cert = tmp_path / "root.crt"
    cert.write_text("cert", encoding="utf-8")
    answers = iter([WH_HOST, WH_USER])
    monkeypatch.setattr("benchling_tools.cli._prompts_available", lambda *, secret_on_stdin: True)
    monkeypatch.setattr("benchling_tools.cli._prompt", lambda label, *, tty: next(answers))
    monkeypatch.setattr("benchling_tools.cli.getpass.getpass", lambda prompt="": WH_PASS)
    _, connector = _make_connector()
    monkeypatch.setattr(
        "benchling_tools.warehouse._load_psycopg",
        lambda: type("Psycopg", (), {"connect": staticmethod(connector)})(),
    )
    r_ok = CliRunner().invoke(
        cli.app,
        ["warehouse", "login", "--env", "dev", "--sslrootcert", str(cert)],
    )
    assert r_ok.exit_code == 0, r_ok.stdout
    assert json.loads(r_ok.stdout)["data"]["sslrootcert"] == str(cert)

    # Interactive EOFError and empty getpass
    monkeypatch.setattr(
        "benchling_tools.cli.getpass.getpass",
        lambda prompt="": (_ for _ in ()).throw(EOFError()),
    )
    r_eof = CliRunner().invoke(
        cli.app, ["warehouse", "login", "--env", "dev", "--host", WH_HOST, "--username", WH_USER]
    )
    assert r_eof.exit_code == 2

    monkeypatch.setattr("benchling_tools.cli.getpass.getpass", lambda prompt="": "")
    r_blank = CliRunner().invoke(
        cli.app, ["warehouse", "login", "--env", "dev", "--host", WH_HOST, "--username", WH_USER]
    )
    assert r_blank.exit_code == 2

    # Logout succeeds, then second logout returns validation error
    assert CliRunner().invoke(cli.app, ["warehouse", "logout", "--env", "dev"]).exit_code == 0
    assert CliRunner().invoke(cli.app, ["warehouse", "logout", "--env", "dev"]).exit_code == 2


def test_warehouse_edge_cases_and_error_paths(monkeypatch) -> None:
    configure_env("dev", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    store = EnvironmentConfigStore()

    # Invalid env names and empty password
    with pytest.raises(ValidationError):
        warehouse_login(store, name="BAD_ENV", host=WH_HOST, username=WH_USER, password=WH_PASS)
    with pytest.raises(ValidationError):
        warehouse_login(store, name="dev", host=WH_HOST, username=WH_USER, password="  ")
    with pytest.raises(ValidationError):
        warehouse_logout(store, name="BAD_ENV")

    # Invalid database / username / sslrootcert control chars & blank sslrootcert
    from pydantic import ValidationError as PydanticValidationError

    with pytest.raises(PydanticValidationError):
        WarehouseConfig(host=WH_HOST, username=WH_USER, database="bad\ndb")
    with pytest.raises(PydanticValidationError):
        WarehouseConfig(host=WH_HOST, username="bad\nuser")
    with pytest.raises(PydanticValidationError):
        WarehouseConfig(host=WH_HOST, username=WH_USER, sslrootcert="bad\npath")
    assert WarehouseConfig(host=WH_HOST, username=WH_USER, sslrootcert="  ").sslrootcert is None

    # Non-auth connect error -> UpstreamError; verification query error -> UpstreamError
    with pytest.raises(UpstreamError):
        warehouse_login(
            store,
            name="dev",
            host=WH_HOST,
            username=WH_USER,
            password=WH_PASS,
            connector=_make_connector(error=RuntimeError("connection refused"))[1],
        )

    bad_cur = FakeCursor(error=RuntimeError("permission denied"))
    bad_conn = FakeConnection(bad_cur)
    bad_conn.rollback = lambda: (_ for _ in ()).throw(RuntimeError("rollback boom"))  # type: ignore[method-assign]
    with pytest.raises(UpstreamError):
        warehouse_login(
            store,
            name="dev",
            host=WH_HOST,
            username=WH_USER,
            password=WH_PASS,
            connector=_make_connector(bad_conn)[1],
        )

    # Logout with orphaned password only (no warehouse config in json)
    warehouse_keychain().set("dev", WH_PASS)
    warehouse_logout(store, name="dev")
    assert warehouse_keychain().get("dev") is None

    # Logout rollback when set_warehouse fails
    store.set_warehouse("dev", WarehouseConfig(host=WH_HOST, username=WH_USER))
    warehouse_keychain().set("dev", WH_PASS)
    with monkeypatch.context() as mp:
        mp.setattr(
            EnvironmentConfigStore,
            "set_warehouse",
            lambda self, name, wh: (_ for _ in ()).throw(OSError("io error")),
        )
        with pytest.raises(OSError):
            warehouse_logout(store, name="dev")
    assert warehouse_keychain().get("dev") == WH_PASS

    # Query validation errors (format, limit, timeout) & edge SQL lexing
    env = store.resolve("dev")
    with pytest.raises(ValidationError):
        execute_warehouse_query(env, sql="SELECT 1", output_format="xml")
    with pytest.raises(ValidationError):
        execute_warehouse_query(env, sql="SELECT 1", limit=0)
    with pytest.raises(ValidationError):
        execute_warehouse_query(env, sql="SELECT 1", timeout_seconds=0)

    assert validate_read_only_sql("SELECT E'a''b' AS x, \"ab\" AS y, $1 FROM t") == (
        "SELECT E'a''b' AS x, \"ab\" AS y, $1 FROM t"
    )

    # Empty description & fallback object serialization & unnamed column
    class _Obj:
        def __str__(self) -> str:
            return "custom-obj"

    cur_empty = FakeCursor(description=None, rows=[])
    res_empty = execute_warehouse_query(
        env, sql="SELECT 1", connector=_make_connector(FakeConnection(cur_empty))[1]
    )
    assert res_empty["columns"] == []
    assert res_empty["rows"] == []

    cur_obj = FakeCursor(description=[("",)], rows=[(_Obj(),)])
    res_obj = execute_warehouse_query(
        env, sql="SELECT 1", connector=_make_connector(FakeConnection(cur_obj))[1]
    )
    assert res_obj["columns"] == ["column_1"]
    assert res_obj["rows"] == [{"column_1": "custom-obj"}]

    # SQL from stdin via --sql-file -
    _, connector = _make_connector(FakeConnection(FakeCursor(description=[("n",)], rows=[(7,)])))
    monkeypatch.setattr(
        "benchling_tools.warehouse._load_psycopg",
        lambda: type("Psycopg", (), {"connect": staticmethod(connector)})(),
    )
    r_stdin = CliRunner().invoke(
        cli.app, ["warehouse", "query", "--sql-file", "-", "--env", "dev"], input="SELECT 7 AS n"
    )
    assert r_stdin.exit_code == 0, r_stdin.stdout
    assert json.loads(r_stdin.stdout)["data"]["rows"] == [{"n": 7}]

    # Invalid warehouse record in environments.json
    raw = json.loads(store.environments_path.read_text(encoding="utf-8"))
    raw["environments"]["dev"]["warehouse"] = "not-a-dict"
    store.environments_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValidationError):
        store.resolve("dev")

    raw["environments"]["dev"]["warehouse"] = {
        "host": WH_HOST,
        "username": WH_USER,
        "sslmode": "disable",
    }
    store.environments_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValidationError):
        store.resolve("dev")


def test_warehouse_unique_column_keys_no_collision(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_env("dev", "https://sandbox.benchling.com")
    store = EnvironmentConfigStore()
    warehouse_login(
        store,
        name="dev",
        host=WH_HOST,
        username=WH_USER,
        password=WH_PASS,
        connector=_make_connector(FakeConnection(FakeCursor(description=[("ok",)], rows=[(1,)])))[
            1
        ],
    )
    env = store.resolve("dev")
    cur = FakeCursor(description=[("id",), ("id_2",), ("id",)], rows=[(1, 2, 3)])
    result = execute_warehouse_query(
        env,
        sql="SELECT 1 AS id, 2 AS id_2, 3 AS id",
        connector=_make_connector(FakeConnection(cur))[1],
    )
    assert result["columns"] == ["id", "id_2", "id"]
    assert result["rows"] == [{"id": 1, "id_2": 2, "id_3": 3}]


def test_warehouse_sql_edge_cases_and_bounds(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Escaped double quotes inside identifier, Unicode identifiers, nested block comments with CR/LF
    assert validate_read_only_sql('SELECT "a""b", café FROM "my""table"') == (
        'SELECT "a""b", café FROM "my""table"'
    )
    nested = "/* outer\n/* inner\r*/ still outer */ SELECT 1; -- trailing note\n"
    assert validate_read_only_sql(nested) == "/* outer\n/* inner\r*/ still outer */ SELECT 1"
    assert validate_read_only_sql("SELECT 1; /* trailing block */") == "SELECT 1"

    for empty_sql in ("", "   \n\t  ", "-- comment only", "/* block only */"):
        with pytest.raises(ValidationError):
            validate_read_only_sql(empty_sql)

    configure_env("dev", "https://sandbox.benchling.com")
    store = EnvironmentConfigStore()
    warehouse_login(
        store,
        name="dev",
        host=WH_HOST,
        username=WH_USER,
        password=WH_PASS,
        connector=_make_connector(FakeConnection(FakeCursor(description=[("ok",)], rows=[(1,)])))[
            1
        ],
    )
    env = store.resolve("dev")

    # Limit and timeout boundaries (1, max, max+1)
    for limit_val, timeout_val in ((1, 1), (10_000, 300)):
        cur = FakeCursor(description=[("n",)], rows=[(1,)])
        out = execute_warehouse_query(
            env,
            sql="SELECT 1 AS n",
            limit=limit_val,
            timeout_seconds=timeout_val,
            connector=_make_connector(FakeConnection(cur))[1],
        )
        assert out["limit"] == limit_val
        assert out["timeout_seconds"] == timeout_val
    with pytest.raises(ValidationError):
        execute_warehouse_query(env, sql="SELECT 1", limit=10_001)
    with pytest.raises(ValidationError):
        execute_warehouse_query(env, sql="SELECT 1", timeout_seconds=301)


def test_warehouse_coverage_error_paths_and_rollback(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchling_tools.credentials import collect_status
    from benchling_tools.warehouse import (
        _column_names,
        _read_file,
        _rollback_warehouse,
        build_warehouse_config,
        connect_warehouse,
    )

    configure_env("dev", "https://sandbox.benchling.com")
    store = EnvironmentConfigStore()

    # Non-ValueError Pydantic validation error (port out of range -> ge=1)
    with pytest.raises(ValidationError, match="greater than or equal to 1"):
        build_warehouse_config(env="dev", host=WH_HOST, port=0, username=WH_USER)

    # Bypassed sslmode in connect_warehouse
    bad_cfg = WarehouseConfig.model_construct(
        host=WH_HOST,
        port=5432,
        database="warehouse",
        username=WH_USER,
        sslmode="disable",
        sslrootcert=None,
    )
    with pytest.raises(ValidationError, match="verify-ca"):
        connect_warehouse(bad_cfg, WH_PASS)

    # BenchlingAgentError passthrough in connect, verify, and query + password redaction
    good_cfg = build_warehouse_config(env="dev", host=WH_HOST, username=WH_USER)
    with pytest.raises(ValidationError, match="boom-connect"):
        connect_warehouse(
            good_cfg,
            WH_PASS,
            connector=lambda **kw: (_ for _ in ()).throw(ValidationError("boom-connect")),
        )

    with pytest.raises(ValidationError, match="boom-verify"):
        warehouse_login(
            store,
            name="dev",
            host=WH_HOST,
            username=WH_USER,
            password=WH_PASS,
            connector=_make_connector(
                FakeConnection(FakeCursor(error=ValidationError("boom-verify")))
            )[1],
        )

    # Password redaction in connect error
    with pytest.raises(UpstreamError) as exc_info:
        connect_warehouse(
            good_cfg,
            WH_PASS,
            connector=lambda **kw: (_ for _ in ()).throw(RuntimeError(f"failed with {WH_PASS}")),
        )
    assert WH_PASS not in str(exc_info.value)

    # Login with sslrootcert so collect_status covers sslrootcert branch
    cert_file = tmp_path / "root.crt"
    cert_file.write_text("DUMMY-CERT", encoding="utf-8")
    warehouse_login(
        store,
        name="dev",
        host=WH_HOST,
        username=WH_USER,
        password=WH_PASS,
        sslrootcert=str(cert_file),
        connector=_make_connector(FakeConnection(FakeCursor(description=[("ok",)], rows=[(1,)])))[
            1
        ],
    )
    status = collect_status(store, Keychain(), name="dev", check=False)
    assert status.environments["dev"]["warehouse"]["sslrootcert"] == str(cert_file)

    # Login overwrite failure restores previous password + covers BenchlingAgentError rollback
    with monkeypatch.context() as mp:
        mp.setattr(
            EnvironmentConfigStore,
            "set_warehouse",
            lambda self, name, wh: (_ for _ in ()).throw(ValidationError("write blocked")),
        )
        with pytest.raises(ValidationError, match="write blocked"):
            warehouse_login(
                store,
                name="dev",
                host=WH_HOST,
                username=WH_USER,
                password="new-password-value",
                connector=_make_connector(
                    FakeConnection(FakeCursor(description=[("ok",)], rows=[(1,)]))
                )[1],
            )
    assert warehouse_keychain().get("dev") == WH_PASS

    # _rollback_warehouse failure raises AuthenticationError; _read_file on missing path
    empty_store = EnvironmentConfigStore(tmp_path / "missing-home")
    assert _read_file(empty_store) is None
    _rollback_warehouse(empty_store, warehouse_keychain(), "dev", WH_PASS, None)

    class _FailingKeychain(Keychain):
        def set(self, account: str, secret: str) -> None:
            raise RuntimeError("keychain offline")

    with pytest.raises(AuthenticationError, match="could not be restored"):
        _rollback_warehouse(store, _FailingKeychain(), "dev", WH_PASS, None)

    # Query BenchlingAgentError passthrough and rollback exception in finally
    class _QueryErrConn(FakeConnection):
        def rollback(self) -> None:
            raise RuntimeError("rollback failed")

    env = store.resolve("dev")
    with pytest.raises(ValidationError, match="boom-query"):
        execute_warehouse_query(
            env,
            sql="SELECT 42",
            connector=_make_connector(
                _QueryErrConn(FakeCursor(error=ValidationError("boom-query")))
            )[1],
        )

    # _column_names with non-sequence / non-named object
    assert _column_names([object()]) == ["column_1"]

    # warehouse_logout when config exists, keyring entry is missing, and set_warehouse fails
    warehouse_keychain().delete("dev")
    with monkeypatch.context() as mp:
        mp.setattr(
            EnvironmentConfigStore,
            "set_warehouse",
            lambda self, name, wh: (_ for _ in ()).throw(OSError("disk full")),
        )
        with pytest.raises(OSError, match="disk full"):
            warehouse_logout(store, name="dev")
    assert warehouse_keychain().get("dev") is None

    # auth logout rollback restores warehouse password when store.remove fails
    warehouse_keychain().set("dev", WH_PASS)
    with monkeypatch.context() as mp:
        mp.setattr(
            EnvironmentConfigStore,
            "remove",
            lambda self, name: (_ for _ in ()).throw(OSError("cannot remove")),
        )
        with pytest.raises(OSError, match="cannot remove"):
            oauth_logout(store, Keychain(), name="dev")
    assert warehouse_keychain().get("dev") == WH_PASS


def test_warehouse_cli_stdin_crlf_and_noninteractive_partial_flags(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_env("dev", "https://sandbox.benchling.com")
    _, connector = _make_connector(FakeConnection(FakeCursor(description=[("ok",)], rows=[(1,)])))
    monkeypatch.setattr(
        "benchling_tools.warehouse._load_psycopg",
        lambda: type("Psycopg", (), {"connect": staticmethod(connector)})(),
    )

    # Non-interactive login with --password-stdin but missing --host and --username (password=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    r_missing = CliRunner().invoke(
        cli.app,
        ["warehouse", "login", "--env", "dev", "--password-stdin"],
        input=f"{WH_PASS}\r\n",
    )
    assert r_missing.exit_code == 2
    payload = json.loads(r_missing.stdout)
    assert payload["error"]["details"]["missing_flags"] == ["--host", "--username"]

    # --password-stdin with CRLF
    r_crlf = CliRunner().invoke(
        cli.app,
        [
            "warehouse",
            "login",
            "--env",
            "dev",
            "--host",
            WH_HOST,
            "--username",
            WH_USER,
            "--password-stdin",
        ],
        input=f"{WH_PASS}\r\n",
    )
    assert r_crlf.exit_code == 0, r_crlf.stdout
    assert warehouse_keychain().get("dev") == WH_PASS

    # --password-stdin with no trailing newline
    r_nonewline = CliRunner().invoke(
        cli.app,
        [
            "warehouse",
            "login",
            "--env",
            "dev",
            "--host",
            WH_HOST,
            "--username",
            WH_USER,
            "--password-stdin",
        ],
        input=WH_PASS,
    )
    assert r_nonewline.exit_code == 0, r_nonewline.stdout
    assert warehouse_keychain().get("dev") == WH_PASS


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT E'ok'; DROP TABLE t",
        'SELECT "col"; DELETE FROM t',
        "SELECT $$ok$$; INSERT INTO t VALUES (1)",
        "SELECT $$a$$; DROP TABLE t; SELECT $$b$$",
        "-- first comment\nDROP TABLE t\n-- second comment",
        "-- first comment\rDROP TABLE t\r-- second comment",
        "SELECT * INTO evil FROM t;",
        "SELECT 1;;",
    ],
)
def test_validate_read_only_sql_catches_writes_after_quotes_comments_and_trailing_semicolon(
    sql: str,
) -> None:
    with pytest.raises(ValidationError):
        validate_read_only_sql(sql)


def test_warehouse_connection_safety_redaction_auth_errors_and_keychain(
    tmp_path: Any,
) -> None:
    from benchling_tools.keychain import WAREHOUSE_SERVICE_NAME
    from benchling_tools.warehouse import _is_auth_error, connect_warehouse

    config = WarehouseConfig(host=WH_HOST, username=WH_USER, database="warehouse")
    conn = FakeConnection(FakeCursor(description=[("ok",)], rows=[(1,)]))
    calls, connector = _make_connector(conn)
    connect_warehouse(config, WH_PASS, timeout_seconds=60, connector=connector)
    assert calls[0]["autocommit"] is False
    assert calls[0]["connect_timeout"] == 30
    assert calls[0]["password"] == WH_PASS

    # Connection error containing the password must redact it
    secret_pw = "unique-redaction-secret-9981"

    def failing_connector(**kwargs: Any) -> Any:
        raise RuntimeError(f"failed with password={secret_pw}")

    with pytest.raises(UpstreamError) as exc_info:
        connect_warehouse(config, secret_pw, timeout_seconds=10, connector=failing_connector)
    assert secret_pw not in str(exc_info.value)

    # _is_auth_error matches class name and PostgreSQL auth error messages
    class AuthenticationFailure(Exception):
        pass

    assert _is_auth_error(AuthenticationFailure("denied")) is True
    assert _is_auth_error(RuntimeError("FATAL: authentication failed for user")) is True
    assert _is_auth_error(RuntimeError("FATAL: no pg_hba.conf entry for host")) is True
    assert _is_auth_error(RuntimeError("connection refused")) is False

    # warehouse_keychain passes custom backend and WAREHOUSE_SERVICE_NAME
    class DummyBackend:
        priority = 1

        def __init__(self) -> None:
            self.data: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, key: str) -> str | None:
            return self.data.get((service, key))

        def set_password(self, service: str, key: str, value: str) -> None:
            self.data[(service, key)] = value

        def delete_password(self, service: str, key: str) -> None:
            self.data.pop((service, key), None)

    backend = DummyBackend()
    kc = warehouse_keychain(backend)
    kc.set("dev", "pw1")
    assert backend.data[(WAREHOUSE_SERVICE_NAME, "dev")] == "pw1"


def test_warehouse_query_exact_limit_timeout_columns_json_values_and_rollback(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from benchling_tools.warehouse import _json_value, _unique_column_keys

    configure_env("dev", "https://sandbox.benchling.com")
    store = EnvironmentConfigStore()

    # Exact-limit rows -> truncated is False; statement_timeout uses exact ms; Column(name=...) works
    cursor = FakeCursor(
        description=[SimpleNamespace(name="col_a"), SimpleNamespace(name="col_a")],  # type: ignore[list-item]
        rows=[(1, 2), (3, 4)],
    )
    conn = FakeConnection(cursor)
    _, connector = _make_connector(conn)
    warehouse_login(
        store,
        name="dev",
        host=WH_HOST,
        username=WH_USER,
        password=WH_PASS,
        timeout_seconds=12,
        connector=connector,
    )
    assert "SET LOCAL statement_timeout = '12000ms'" in cursor.executed

    cursor.executed.clear()
    env = store.resolve("dev")
    result = execute_warehouse_query(
        env,
        sql="SELECT 1, 2",
        limit=2,
        timeout_seconds=15,
        connector=connector,
    )
    assert result["truncated"] is False
    assert result["row_count"] == 2
    assert result["columns"] == ["col_a", "col_a"]
    assert list(result["rows"][0].keys()) == ["col_a", "col_a_2"]
    assert "SET LOCAL statement_timeout = '15000ms'" in cursor.executed

    # Three duplicate columns + pre-existing suffixed collision
    assert _unique_column_keys(["id", "id", "id", "id_2"]) == ["id", "id_2", "id_3", "id_2_2"]

    # _json_value converts nested list items
    assert _json_value([Decimal("1.5"), date(2026, 1, 2)]) == ["1.5", "2026-01-02"]

    # warehouse_login rollback restores previous environments.json when set_warehouse fails mid-write
    original_bytes = store.environments_path.read_bytes()

    def corrupt_and_fail(
        self: EnvironmentConfigStore, name: str, wh: WarehouseConfig | None
    ) -> Any:
        self.environments_path.write_text("corrupted", encoding="utf-8")
        raise OSError("disk full")

    with monkeypatch.context() as mp:
        mp.setattr(EnvironmentConfigStore, "set_warehouse", corrupt_and_fail)
        with pytest.raises(AuthenticationError):
            warehouse_login(
                store,
                name="dev",
                host=WH_HOST,
                username=WH_USER,
                password="new-password",
                connector=connector,
            )
    assert store.environments_path.read_bytes() == original_bytes
    assert warehouse_keychain().get("dev") == WH_PASS


def _mcp_outcome(reply: Any) -> tuple[bool, Any]:
    if reply.structuredContent is None:
        return False, None
    body = reply.structuredContent
    if not body["ok"]:
        return False, None
    return True, (body["data"]["limit"], body["data"]["timeout_seconds"])


@pytest.mark.parametrize(
    ("option", "cli_text", "mcp_value", "accepted"),
    [
        ("limit", "2", 2, True),
        ("limit", "1_0", "1_0", True),
        ("limit", "+2", "+2", True),
        ("limit", "٢", "٢", True),
        ("limit", "true", True, False),
        ("limit", "2.0", 2.0, False),
        ("limit", "2.0", "2.0", False),
        ("timeout", "5", 5, True),
        ("timeout", "true", True, False),
        ("timeout", "5.0", 5.0, False),
        ("timeout", "5.0", "5.0", False),
    ],
)
async def test_mcp_limit_and_timeout_accept_what_the_cli_accepts(
    monkeypatch, option: str, cli_text: str, mcp_value: object, accepted: bool
) -> None:
    configure_env("sandbox", "https://your-tenant.benchling.com", "client", SANDBOX_SECRET)
    EnvironmentConfigStore().set_warehouse(
        "sandbox", WarehouseConfig(host=WH_HOST, username=WH_USER)
    )
    warehouse_keychain().set("sandbox", WH_PASS)
    cursor = FakeCursor(description=[("id",)], rows=[("etr_1",)])
    _, connector = _make_connector(FakeConnection(cursor))
    monkeypatch.setattr(
        "benchling_tools.warehouse._load_psycopg",
        lambda: type("Psycopg", (), {"connect": staticmethod(connector)})(),
    )
    # The CLI starts its own event loop, so it runs outside this test's loop.
    cli_reply = await asyncio.to_thread(
        CliRunner().invoke,
        cli.app,
        ["warehouse", "query", "--sql", "SELECT 1", f"--{option}", cli_text, "--env", "sandbox"],
    )
    cli_body = json.loads(cli_reply.stdout)
    cli_outcome = (
        (True, (cli_body["data"]["limit"], cli_body["data"]["timeout_seconds"]))
        if cli_body["ok"]
        else (False, None)
    )
    async with Client(build_mcp_server(RuntimePool())._mcp_server) as client:
        mcp_outcome = _mcp_outcome(
            await client.call_tool(
                "warehouse_query", {"env": "sandbox", "sql": "SELECT 1", option: mcp_value}
            )
        )
    assert cli_outcome[0] is accepted
    assert mcp_outcome == cli_outcome


async def test_mcp_warehouse_integer_schemas_say_integer() -> None:
    tools = {
        tool.name: tool for tool in await build_mcp_server(RuntimePool(runtimes={})).list_tools()
    }
    properties = tools["warehouse_query"].inputSchema["properties"]
    for param in ("limit", "timeout"):
        assert properties[param]["type"] == "integer", param
