"""Read-only PostgreSQL access for the Benchling Data Warehouse."""

from __future__ import annotations

import base64
import csv
import importlib
import io
import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import ValidationError as ModelValidationError

from .environment import ENV_NAME, EnvironmentConfigStore, invalid_environment_name, write_private
from .errors import (
    AuthenticationError,
    BenchlingAgentError,
    UnsupportedError,
    UpstreamError,
    ValidationError,
)
from .keychain import Keychain, warehouse_keychain
from .models import ALLOWED_WAREHOUSE_SSLMODES, Environment, WarehouseConfig
from .redact import redact_text, register_secret

DEFAULT_WAREHOUSE_PORT = 5432
DEFAULT_WAREHOUSE_DATABASE = "warehouse"
DEFAULT_WAREHOUSE_SSLMODE = "verify-ca"
DEFAULT_ROW_LIMIT = 100
MAX_ROW_LIMIT = 10_000
DEFAULT_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 300
ALLOWED_FORMATS = frozenset({"json", "csv"})

_ALLOWED_FIRST_KEYWORDS = frozenset({"SELECT", "WITH"})
_FORBIDDEN_KEYWORDS = frozenset(
    {
        "ALTER",
        "ANALYZE",
        "BEGIN",
        "CALL",
        "CLUSTER",
        "COMMENT",
        "COMMIT",
        "COPY",
        "CREATE",
        "DEALLOCATE",
        "DELETE",
        "DISCARD",
        "DO",
        "DROP",
        "EXECUTE",
        "GRANT",
        "IMPORT",
        "INSERT",
        "INTO",
        "LISTEN",
        "LOAD",
        "LOCK",
        "MERGE",
        "NOTIFY",
        "PREPARE",
        "REFRESH",
        "REINDEX",
        "RESET",
        "REVOKE",
        "ROLLBACK",
        "SAVEPOINT",
        "SET",
        "TRUNCATE",
        "UNLISTEN",
        "UPDATE",
        "VACUUM",
    }
)
_DOLLAR_TAG = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")

WarehouseConnector = Callable[..., Any]


def _lex_sql(sql: str) -> list[tuple[str, str, int]]:
    """Tokenize PostgreSQL SQL enough to enforce a single read-only statement.

    Returns a list of ``(kind, text, end_index)`` tuples for significant tokens,
    skipping whitespace and comments. Kinds are ``word``, ``semicolon``, and
    ``other``.
    """
    if "\x00" in sql:
        raise ValidationError("SQL query must not contain NUL bytes")
    tokens: list[tuple[str, str, int]] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        # Line comment: -- ...
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            # PostgreSQL ends a line comment at LF or CR, so a bare CR can hide
            # a second statement from a lexer that only looks for LF.
            ends = [pos for pos in (sql.find("\n", i + 2), sql.find("\r", i + 2)) if pos != -1]
            i = n if not ends else min(ends) + 1
            continue
        # Block comment (PostgreSQL allows nesting): /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql[i] == "/" and i + 1 < n and sql[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth != 0:
                raise ValidationError("SQL query has an unclosed block comment")
            continue
        # Escape string literal: E'...' or e'...'
        if ch in ("E", "e") and i + 1 < n and sql[i + 1] == "'":
            i += 2
            closed = False
            while i < n:
                if sql[i] == "\\":
                    i += 2
                    continue
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValidationError("SQL query has an unclosed string literal")
            tokens.append(("other", "''", i))
            continue
        # Standard single-quoted string literal: '...'
        if ch == "'":
            i += 1
            closed = False
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValidationError("SQL query has an unclosed string literal")
            tokens.append(("other", "''", i))
            continue
        # Double-quoted identifier: "..."
        if ch == '"':
            i += 1
            closed = False
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValidationError("SQL query has an unclosed quoted identifier")
            tokens.append(("other", '""', i))
            continue
        # Dollar-quoted string literal: $$...$$ or $tag$...$tag$
        if ch == "$":
            match = _DOLLAR_TAG.match(sql, i)
            if match is not None:
                tag = match.group(0)
                end_pos = sql.find(tag, match.end())
                if end_pos == -1:
                    raise ValidationError("SQL query has an unclosed dollar-quoted string")
                i = end_pos + len(tag)
                tokens.append(("other", "$$", i))
                continue
        if ch == ";":
            i += 1
            tokens.append(("semicolon", ";", i))
            continue
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] in ("_", "$")):
                i += 1
            tokens.append(("word", sql[start:i], i))
            continue
        i += 1
        tokens.append(("other", ch, i))
    return tokens


def validate_read_only_sql(sql: str) -> str:
    """Validate that ``sql`` is a single read-only SELECT or WITH statement.

    Returns the cleaned SQL string without a trailing semicolon.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise ValidationError("SQL query is required")
    tokens = _lex_sql(sql)
    if not tokens:
        raise ValidationError("SQL query is required")

    semicolon_indices = [idx for idx, (kind, _, _) in enumerate(tokens) if kind == "semicolon"]
    if len(semicolon_indices) > 1 or (
        len(semicolon_indices) == 1 and semicolon_indices[0] != len(tokens) - 1
    ):
        raise ValidationError(
            "Only a single SQL statement is allowed; multiple statements are rejected"
        )

    cleaned = sql
    if semicolon_indices:
        semi_end = tokens[semicolon_indices[0]][2]
        cleaned = sql[: semi_end - 1]
        tokens = tokens[:-1]
    if not tokens:
        raise ValidationError("SQL query is required")

    first_kind, first_text, _ = tokens[0]
    if first_kind != "word" or first_text.upper() not in _ALLOWED_FIRST_KEYWORDS:
        raise ValidationError("Only a single read-only SELECT or WITH query is allowed")

    for kind, text, _ in tokens:
        if kind == "word":
            upper = text.upper()
            if upper in _FORBIDDEN_KEYWORDS:
                raise ValidationError(
                    f"SQL keyword {upper} is not allowed in read-only warehouse queries",
                    details={"keyword": upper},
                )

    return cleaned.strip()


def build_warehouse_config(
    *,
    env: str,
    host: str,
    port: int = DEFAULT_WAREHOUSE_PORT,
    database: str = DEFAULT_WAREHOUSE_DATABASE,
    username: str,
    sslmode: str = DEFAULT_WAREHOUSE_SSLMODE,
    sslrootcert: str | None = None,
) -> WarehouseConfig:
    """Validate warehouse connection settings without echoing sensitive input."""
    try:
        return WarehouseConfig.model_validate(
            {
                "host": host,
                "port": port,
                "database": database,
                "username": username,
                "sslmode": sslmode,
                "sslrootcert": sslrootcert,
            }
        )
    except ModelValidationError as exc:
        errors = exc.errors()
        first: Mapping[str, Any] = errors[0] if errors else {}
        field_name = str(first.get("loc", ("warehouse",))[0])
        message = str(first.get("msg", "Invalid warehouse configuration"))
        if message.startswith("Value error, "):
            message = message[len("Value error, ") :]
        raise ValidationError(
            message,
            details={"env": env, "field": field_name},
        ) from exc


def _load_psycopg() -> Any:
    try:
        return importlib.import_module("psycopg")
    except ModuleNotFoundError as exc:
        raise UnsupportedError(
            "Warehouse queries require the optional PostgreSQL driver. "
            'Install it with `pip install "benchling-tools[warehouse]"` '
            'or `uv pip install "benchling-tools[warehouse]"`.'
        ) from exc


def _is_auth_error(exc: BaseException) -> bool:
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return (
        "authentication" in name
        or "password authentication failed" in text
        or "authentication failed" in text
        or "no pg_hba.conf entry" in text
    )


def connect_warehouse(
    config: WarehouseConfig,
    password: str,
    *,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    connector: WarehouseConnector | None = None,
) -> Any:
    """Open a read-only, TLS-verified PostgreSQL connection to the warehouse."""
    if config.sslmode not in ALLOWED_WAREHOUSE_SSLMODES:
        raise ValidationError(
            "Warehouse connections require sslmode=verify-ca or sslmode=verify-full",
            details={"sslmode": config.sslmode},
        )
    if config.sslrootcert is not None:
        cert_path = Path(config.sslrootcert).expanduser()
        if not cert_path.is_file():
            raise ValidationError(
                "Warehouse sslrootcert file does not exist",
                details={"sslrootcert": config.sslrootcert},
            )
    register_secret(password)
    connect = connector if connector is not None else _load_psycopg().connect
    timeout_ms = timeout_seconds * 1000
    params: dict[str, Any] = {
        "host": config.host,
        "port": config.port,
        "dbname": config.database,
        "user": config.username,
        "password": password,
        "sslmode": config.sslmode,
        # Without this, libpq may use GSSAPI encryption instead of TLS, which
        # skips the certificate checks that verify-ca and verify-full require.
        "gssencmode": "disable",
        "connect_timeout": min(timeout_seconds, 30),
        "options": f"-c default_transaction_read_only=on -c statement_timeout={timeout_ms}",
        "autocommit": False,
    }
    if config.sslrootcert is not None:
        params["sslrootcert"] = str(Path(config.sslrootcert).expanduser())
    try:
        return connect(**params)
    except BenchlingAgentError:
        raise
    except Exception as exc:
        reason = redact_text(str(exc)) or type(exc).__name__
        if _is_auth_error(exc):
            raise AuthenticationError(
                f"Warehouse authentication failed: {reason}",
                details={"host": config.host, "database": config.database},
            ) from exc
        raise UpstreamError(
            f"Could not connect to the warehouse: {reason}",
            details={"host": config.host, "database": config.database},
        ) from exc


def _verify_warehouse_connection(
    config: WarehouseConfig,
    password: str,
    *,
    timeout_seconds: int,
    connector: WarehouseConnector | None,
) -> None:
    conn = connect_warehouse(config, password, timeout_seconds=timeout_seconds, connector=connector)
    try:
        with conn.cursor() as cur:
            cur.execute("BEGIN TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = '{timeout_seconds * 1000}ms'")
            cur.execute("SELECT 1")
            cur.fetchone()
    except BenchlingAgentError:
        raise
    except Exception as exc:
        reason = redact_text(str(exc)) or type(exc).__name__
        raise UpstreamError(
            f"Warehouse verification query failed: {reason}",
            details={"host": config.host, "database": config.database},
        ) from exc
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()


def _read_file(store: EnvironmentConfigStore) -> str | None:
    path = store.environments_path
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8")


def _rollback_warehouse(
    store: EnvironmentConfigStore,
    keychain: Keychain,
    name: str,
    previous_password: str | None,
    previous_file: str | None,
) -> None:
    try:
        if previous_password is None:
            keychain.delete(name)
        else:
            keychain.set(name, previous_password)
        path = store.environments_path
        if previous_file is not None:
            write_private(path, previous_file)
    except Exception as exc:
        raise AuthenticationError(
            "Saving the warehouse configuration failed, and the previous credentials could not be "
            "restored. Run `benchling-tools warehouse login --env NAME` again.",
            details={"env": name, "reason": type(exc).__name__},
        ) from exc


def warehouse_login(
    store: EnvironmentConfigStore,
    keychain: Keychain | None = None,
    *,
    name: str,
    host: str,
    port: int = DEFAULT_WAREHOUSE_PORT,
    database: str = DEFAULT_WAREHOUSE_DATABASE,
    username: str,
    password: str,
    sslmode: str = DEFAULT_WAREHOUSE_SSLMODE,
    sslrootcert: str | None = None,
    timeout_seconds: int = 15,
    connector: WarehouseConnector | None = None,
) -> WarehouseConfig:
    """Verify read-only TLS warehouse credentials, then save them for one environment."""
    if not ENV_NAME.match(name):
        names = store.configured_names() if store.environments_path.exists() else []
        raise invalid_environment_name(name, available=names)
    store.resolve(name)
    if password == "" or password.strip() == "":
        raise ValidationError("Warehouse password is required", details={"env": name})
    register_secret(password)
    config = build_warehouse_config(
        env=name,
        host=host,
        port=port,
        database=database,
        username=username,
        sslmode=sslmode,
        sslrootcert=sslrootcert,
    )
    wh_keychain = keychain if keychain is not None else warehouse_keychain()
    wh_keychain.require()
    _verify_warehouse_connection(
        config, password, timeout_seconds=timeout_seconds, connector=connector
    )
    previous_password = wh_keychain.get(name)
    previous_file = _read_file(store)
    try:
        wh_keychain.set(name, password)
        store.set_warehouse(name, config)
    except BenchlingAgentError:
        _rollback_warehouse(store, wh_keychain, name, previous_password, previous_file)
        raise
    except Exception as exc:
        _rollback_warehouse(store, wh_keychain, name, previous_password, previous_file)
        raise AuthenticationError(
            "Could not save the warehouse configuration after verification succeeded",
            details={"env": name, "reason": type(exc).__name__},
        ) from exc
    return config


def warehouse_logout(
    store: EnvironmentConfigStore,
    keychain: Keychain | None = None,
    *,
    name: str,
) -> None:
    """Remove saved warehouse settings and keychain password for one environment."""
    names = store.configured_names() if store.environments_path.exists() else []
    if not ENV_NAME.match(name):
        raise invalid_environment_name(name, available=names)
    environment = store.resolve(name)
    wh_keychain = keychain if keychain is not None else warehouse_keychain()
    wh_keychain.require()
    password = wh_keychain.get(name)
    if environment.warehouse is None and password is None:
        raise ValidationError(
            f"Warehouse is not configured for environment {name!r}.",
            details={"env": name},
        )
    wh_keychain.delete(name)
    if environment.warehouse is None:
        return
    try:
        store.set_warehouse(name, None)
    except Exception:
        if password is not None:
            wh_keychain.set(name, password)
        raise


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, Mapping):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return str(value)


def _csv_cell(value: Any) -> str:
    normalized = _json_value(value)
    if normalized is None:
        return ""
    if isinstance(normalized, (dict, list)):
        return json.dumps(normalized, separators=(",", ":"))
    return str(normalized)


def _unique_column_keys(columns: Sequence[str]) -> list[str]:
    """Disambiguate duplicate column names for JSON row dictionaries without colliding."""
    used: set[str] = set()
    counts: dict[str, int] = {}
    keys: list[str] = []
    for col in columns:
        if col not in used:
            used.add(col)
            counts[col] = 1
            keys.append(col)
            continue
        suffix = counts.get(col, 1) + 1
        while f"{col}_{suffix}" in used:
            suffix += 1
        candidate = f"{col}_{suffix}"
        used.add(candidate)
        counts[col] = suffix
        keys.append(candidate)
    return keys


def _format_csv(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_csv_cell(cell) for cell in row])
    return buffer.getvalue()


def _column_names(description: Any) -> list[str]:
    if not description:
        return []
    names: list[str] = []
    for idx, col in enumerate(description):
        name = getattr(col, "name", None)
        if name is None and isinstance(col, Sequence) and len(col) > 0:
            name = col[0]
        names.append(str(name) if name else f"column_{idx + 1}")
    return names


def execute_warehouse_query(
    environment: Environment,
    keychain: Keychain | None = None,
    *,
    sql: str,
    output_format: str = "json",
    limit: int = DEFAULT_ROW_LIMIT,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    connector: WarehouseConnector | None = None,
) -> dict[str, Any]:
    """Run one read-only SQL query against the environment's Benchling Warehouse."""
    fmt = output_format.strip().lower()
    if fmt not in ALLOWED_FORMATS:
        raise ValidationError(
            "format must be json or csv",
            details={"format": output_format},
        )
    if limit < 1 or limit > MAX_ROW_LIMIT:
        raise ValidationError(
            f"limit must be from 1 to {MAX_ROW_LIMIT}",
            details={"limit": limit},
        )
    if timeout_seconds < 1 or timeout_seconds > MAX_TIMEOUT_SECONDS:
        raise ValidationError(
            f"timeout must be from 1 to {MAX_TIMEOUT_SECONDS}",
            details={"timeout": timeout_seconds},
        )
    cleaned_sql = validate_read_only_sql(sql)

    if environment.warehouse is None:
        raise AuthenticationError(
            f"Warehouse is not configured for environment {environment.name!r}; "
            f"run `benchling-tools warehouse login --env {environment.name}` in your terminal",
            details={"env": environment.name},
        )
    wh_keychain = keychain if keychain is not None else warehouse_keychain()
    password = wh_keychain.get(environment.name)
    if not password:
        raise AuthenticationError(
            f"No warehouse password is stored for environment {environment.name!r}; "
            f"run `benchling-tools warehouse login --env {environment.name}` in your terminal",
            details={"env": environment.name},
        )

    conn = connect_warehouse(
        environment.warehouse,
        password,
        timeout_seconds=timeout_seconds,
        connector=connector,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("BEGIN TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = '{timeout_seconds * 1000}ms'")
            cur.execute(cleaned_sql)
            columns = _column_names(cur.description)
            raw_rows = list(cur.fetchmany(limit + 1)) if cur.description else []
    except BenchlingAgentError:
        raise
    except Exception as exc:
        reason = redact_text(str(exc)) or type(exc).__name__
        raise UpstreamError(
            f"Warehouse query failed: {reason}",
            details={"env": environment.name},
        ) from exc
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()

    truncated = len(raw_rows) > limit
    rows = raw_rows[:limit]

    if fmt == "csv":
        return {
            "format": "csv",
            "columns": columns,
            "csv": _format_csv(columns, rows),
            "row_count": len(rows),
            "truncated": truncated,
            "limit": limit,
            "timeout_seconds": timeout_seconds,
        }

    row_keys = _unique_column_keys(columns)
    json_rows = [{key: _json_value(value) for key, value in zip(row_keys, row)} for row in rows]
    return {
        "format": "json",
        "columns": columns,
        "rows": json_rows,
        "row_count": len(json_rows),
        "truncated": truncated,
        "limit": limit,
        "timeout_seconds": timeout_seconds,
    }
