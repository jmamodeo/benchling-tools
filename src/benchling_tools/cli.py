"""Typer CLI: every command prints a JSON Envelope on stdout and exits with an ExitCode."""

from __future__ import annotations

import asyncio
import getpass
import inspect
import io
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Annotated, Any, NoReturn, TypeVar

import typer
from pydantic import WithJsonSchema
from typer.core import TyperGroup

from . import __version__, audit, capacity, insights, listing
from .blob_download import download_blob
from .change_spec import CHANGE_SPECIFICATION_SCHEMA, parse_change_specification
from .commands import (
    CLI_ONLY_ATTR,
    TOOL_ATTR,
    Call,
    Command,
    McpParam,
    declare,
    mcp_integer,
    surface_text,
)
from .credentials import build_environment, collect_status, login, login_fix_values, logout
from .environment import (
    ENV_NAME,
    EnvironmentConfigStore,
    check_apply_allowed,
    invalid_environment_name,
)
from .errors import (
    AuthenticationError,
    BenchlingAgentError,
    ExitCode,
    UpstreamError,
    UsageError,
    ValidationError,
)
from .export import export_dataset, export_entries, multi_entry_requested
from .keychain import Keychain, bind_login_fix
from .models import Envelope, PlanFamily
from .redact import redact_text
from .results_diff import diff_results
from .results_find import DEFAULT_MAX_PAGES, MAX_PAGES_LIMIT, find_results
from .row_filter import count_tables, filter_page, parse_where
from .runtime import Runtime
from .services import part_content
from .skill import find_skill_md
from .stale import annotate_rows, check_result_tables

# Typer may vendor click, so take click's exception classes from one typer exports.
_CLICK_USAGE_ERROR: Any = typer.BadParameter.__mro__[1]
_CLICK_EXCEPTION: Any = _CLICK_USAGE_ERROR.__mro__[1]


class RootGroup(TyperGroup):
    """The root command. A click usage error prints a usage_error envelope on stdout.

    An unknown command or option, a missing or invalid argument, and a missing
    subcommand exit with ExitCode.USAGE, not the validation code. A bare
    ``benchling-tools`` still prints the help, and exits with the same code.
    """

    def main(
        self,
        args: Sequence[str] | None = None,
        prog_name: str | None = None,
        complete_var: str | None = None,
        standalone_mode: bool = True,
        windows_expand_args: bool = True,
        **extra: Any,
    ) -> Any:
        if not standalone_mode:
            return super().main(args, prog_name, complete_var, False, windows_expand_args, **extra)
        try:
            code = super().main(args, prog_name, complete_var, False, windows_expand_args, **extra)
        except _CLICK_USAGE_ERROR as exc:
            code = _usage_failure(exc)
        except _CLICK_EXCEPTION as exc:
            exc.show()
            code = exc.exit_code
        except typer.Abort:
            typer.echo("Aborted!", err=True)
            code = 1
        sys.exit(code if isinstance(code, int) else 0)


_PENDING_SOURCES_HINT = (
    "Pass exactly one of --entry, --plan, --id, or --schema with --created-after."
)

# Curated hints for an unknown option, keyed by (command path, option). An option of
# None matches every unknown option on that command.
_OPTION_HINTS: dict[tuple[str, str | None], str] = {
    ("results list", "--plan"): (
        "results list takes no plan; use results pending --plan PLAN or results verify PLAN."
    ),
    ("results pending", None): _PENDING_SOURCES_HINT,
}

_ENTRY_LIKE_REF = re.compile(r"^(etr_\w+|[A-Za-z][A-Za-z0-9]*-?\d+|https?://\S+)$")
_PLAN_ID = re.compile(r"^[0-9a-f]{32}$")
_EXTRA_ARGUMENTS = re.compile(r"^Got unexpected extra argument(?:s|\(s\))? \((.*)\)$")


def _long_options(ctx: Any) -> list[str]:
    """The command's long options, in declaration order, without --help."""
    options: list[str] = []
    for param in ctx.command.get_params(ctx):
        if getattr(param, "param_type_name", None) != "option":
            continue
        for name in [*param.opts, *param.secondary_opts]:
            if name.startswith("--") and name != "--help" and name not in options:
                options.append(name)
    return options


def _usage_hints(exc: Any, ctx: Any) -> dict[str, Any]:
    """valid_options and a hint that name the right alternative for this command."""
    path = " ".join(ctx.command_path.split()[1:])
    option_name = getattr(exc, "option_name", None)
    if ctx.parent is None and option_name in ("--env", "-e"):
        return {"hint": "--env is a command option: benchling-tools entry get REF --env NAME"}
    options = _long_options(ctx)
    if type(exc).__name__ == "NoSuchOption":
        hint = _OPTION_HINTS.get((path, option_name)) or _OPTION_HINTS.get((path, None))
        return {"valid_options": options, **({"hint": hint} if hint else {})}
    extra = _EXTRA_ARGUMENTS.match(getattr(exc, "message", "") or "")
    if extra and "--entry" in options:
        for value in extra.group(1).split():
            if _PLAN_ID.fullmatch(value) and "--plan" in options:
                return {"hint": f"Pass the plan with --plan {value}"}
            if _ENTRY_LIKE_REF.fullmatch(value):
                return {"hint": f"Pass the entry with --entry {value}"}
    return {}


def _usage_failure(exc: Any) -> int:
    """Print the usage_error envelope for a click usage error and return its exit code."""
    ctx = exc.ctx
    if type(exc).__name__ == "NoArgsIsHelpError" and ctx is not None:
        typer.echo(ctx.get_help())
        return int(ExitCode.USAGE)
    details: dict[str, Any] = {}
    if ctx is not None:
        details = {
            "command": ctx.command_path,
            "usage": ctx.get_usage(),
            "help": f"{ctx.command_path} --help",
            **_usage_hints(exc, ctx),
        }
    error = UsageError(exc.format_message(), details=details)
    _emit(Envelope.failure(error))
    return int(error.exit_code)


app = typer.Typer(
    name="benchling-tools",
    cls=RootGroup,
    help="Safe, auditable tools for structured Benchling entry data.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)
auth_app = typer.Typer(help="Log in, log out, and inspect saved environments.")
entry_app = typer.Typer(help="Resolve, list, fetch, and inspect entries.")
entry_fields_app = typer.Typer(help="Read entry schema fields.")
template_app = typer.Typer(help="List and inspect entry templates.")
folder_app = typer.Typer(help="Read notebook folders.")
users_app = typer.Typer(help="List and read users.")
section_app = typer.Typer(help="Read entry sections.")
part_app = typer.Typer(help="Read document parts.")
table_app = typer.Typer(help="Read unstructured tables.")
schema_app = typer.Typer(help="List and read entry, result, and run schemas.")
results_app = typer.Typer(help="Read result records and results-table rows.")
blob_app = typer.Typer(help="Read blob or attachment metadata and download files.")
container_app = typer.Typer(help="Read and search inventory containers.")
container_schema_app = typer.Typer(help="List container schemas.")
audit_app = typer.Typer(help="Read audit-log records and one object's change history.")
insights_app = typer.Typer(
    help="Read Insights dashboards, their blocks, and custom warehouse views."
)
insights_dashboards_app = typer.Typer(help="List and read Insights SQL dashboards.")
insights_blocks_app = typer.Typer(help="Read Insights SQL dashboard blocks.")
insights_views_app = typer.Typer(help="List and read custom warehouse views.")
changes_app = typer.Typer(help="Preview and explicitly apply safe changes.")
mcp_app = typer.Typer(help="Run the local MCP server.")
skill_app = typer.Typer(help="Locate and print the SKILL.md installed with this package.")

app.add_typer(auth_app, name="auth")
app.add_typer(entry_app, name="entry")
entry_app.add_typer(entry_fields_app, name="fields")
app.add_typer(template_app, name="template")
app.add_typer(folder_app, name="folder")
app.add_typer(users_app, name="users")
app.add_typer(section_app, name="section")
app.add_typer(part_app, name="part")
app.add_typer(table_app, name="table")
app.add_typer(schema_app, name="schema")
app.add_typer(results_app, name="results")
app.add_typer(blob_app, name="blob")
app.add_typer(container_app, name="container")
container_app.add_typer(container_schema_app, name="schema")
app.add_typer(audit_app, name="audit")
app.add_typer(insights_app, name="insights")
insights_app.add_typer(insights_dashboards_app, name="dashboards")
insights_app.add_typer(insights_blocks_app, name="blocks")
insights_app.add_typer(insights_views_app, name="views")
app.add_typer(changes_app, name="changes")
app.add_typer(mcp_app, name="mcp")
app.add_typer(skill_app, name="skill")


def _show_version(value: bool) -> None:
    if value:
        typer.echo(f"benchling-tools {__version__}")
        raise typer.Exit()


@app.callback()
def root(
    version: bool = typer.Option(
        False, "--version", callback=_show_version, is_eager=True, help="Show version and exit."
    ),
) -> None:
    """Safe, auditable tools for structured Benchling entry data."""


def _env_on_command_line(ctx: typer.Context, env: str | None) -> bool:
    """True only when --env was typed, not filled from a default or a variable."""
    # Typer may vendor click, so compare the ParameterSource member by name.
    source = getattr(ctx.get_parameter_source("env"), "name", None)
    return bool(env) and source == "COMMANDLINE"


def _json(value: Any) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def _emit(envelope: Envelope[Any]) -> None:
    typer.echo(_json(envelope))


class CliCall(Call):
    """A command run from the command line. The runtime is built from --env."""

    def __init__(self, env: str | None, *, env_on_command_line: bool = False) -> None:
        super().__init__(env)
        self.env_on_command_line = env_on_command_line

    def _open(self) -> Runtime:
        return Runtime(self.env)

    def authorize_apply(self, confirm_env: str | None) -> None:
        """Refuse a protected env unless --env and --confirm-env both name it.

        The saved environment is checked before the keychain or the network is
        touched, then the runtime's environment is checked again.
        """
        environment = EnvironmentConfigStore().resolve(self.env)
        check_apply_allowed(
            environment,
            env_on_command_line=self.env_on_command_line,
            confirm_env=confirm_env,
        )
        check_apply_allowed(
            self.runtime.environment,
            env_on_command_line=self.env_on_command_line,
            confirm_env=confirm_env,
        )

    async def close(self) -> None:
        if self._runtime is not None:
            await self._runtime.close()


def _execute(call: Call, declared: Command, arguments: dict[str, Any]) -> None:
    """Run a declared command and print its envelope; failures exit with their code."""

    async def run() -> Any:
        try:
            return await declared.function(call, **arguments)
        finally:
            await call.close()

    try:
        result = asyncio.run(run())
    except BenchlingAgentError as exc:
        _emit(Envelope.failure(exc, **call.envelope_meta()))
        raise typer.Exit(int(exc.exit_code)) from None
    except Exception as exc:
        error = UpstreamError("Unexpected local failure", details={"type": type(exc).__name__})
        _emit(Envelope.failure(error, **call.envelope_meta()))
        raise typer.Exit(int(ExitCode.UPSTREAM)) from None
    _emit(Envelope.success(result, **call.envelope_meta()))


_F = TypeVar("_F", bound=Callable[..., Any])

_ENV_PARAMETER = inspect.Parameter(
    "env",
    inspect.Parameter.POSITIONAL_OR_KEYWORD,
    annotation=str | None,
    default=typer.Option(None, "--env", "-e", help="Environment name."),
)


def command(
    *,
    read_only: bool,
    destructive: bool = False,
    needs_env: bool = True,
    cli_only: tuple[str, ...] = (),
    mcp_params: dict[str, McpParam] | None = None,
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., None]]:
    """Declare a command once for the CLI and its MCP tool.

    The decorated function is async and takes a Call first. Typer gets a sync
    callback with the same options; the MCP server reads the declaration.
    read_only and destructive become the tool's hints. needs_env adds the
    required MCP env argument. cli_only parameters are not offered as tool
    arguments, and mcp_params present a parameter differently to MCP.
    """

    def decorate(function: Callable[..., Awaitable[Any]]) -> Callable[..., None]:
        declared = declare(
            function,
            read_only=read_only,
            destructive=destructive,
            needs_env=needs_env,
            cli_only=cli_only,
            mcp_params=mcp_params,
        )

        def callback(ctx: typer.Context, **arguments: Any) -> None:
            env = arguments.pop("env") if needs_env else None
            call = CliCall(env, env_on_command_line=_env_on_command_line(ctx, env))
            _execute(call, declared, arguments)

        signature = declared.cli_signature(typer.Context)
        if needs_env:
            params = list(signature.parameters.values())
            params.insert(1, _ENV_PARAMETER)
            signature = signature.replace(parameters=params)
        callback.__name__ = function.__name__
        callback.__qualname__ = function.__qualname__
        callback.__doc__ = surface_text(declared.doc, "cli")
        callback.__annotations__ = {
            name: param.annotation for name, param in signature.parameters.items()
        }
        callback.__signature__ = signature  # type: ignore[attr-defined]
        setattr(callback, TOOL_ATTR, declared)
        return callback

    return decorate


def cli_only(reason: str) -> Callable[[_F], _F]:
    """Mark a command that has no MCP tool, with the reason."""

    def mark(function: _F) -> _F:
        setattr(function, CLI_ONLY_ATTR, reason)
        return function

    return mark


def _prompt(label: str, *, tty: bool) -> str:
    """Read one non-secret line. --secret-stdin keeps stdin free for the secret."""
    if tty:
        line = _read_terminal(label)
    else:
        typer.echo(f"{label}: ", nl=False, err=True)
        line = sys.stdin.readline()
    if not line.strip():
        raise ValidationError(f"{label} is required")
    return line.strip()


def _read_terminal(label: str) -> str:
    """Prompt on the controlling terminal so a piped secret is not consumed.

    Builtin open(..., "r+") is rejected on Linux and macOS: a terminal is not
    seekable, and Python's text wrapper tries to seek. os.open plus FileIO
    is the mode the standard library uses for /dev/tty.
    """
    prompt = f"{label}: "
    try:
        if os.name == "nt":
            with (
                open("CONOUT$", "w", encoding="utf-8") as output,
                open("CONIN$", encoding="utf-8") as incoming,
            ):
                output.write(prompt)
                output.flush()
                return incoming.readline()
        return _read_posix_tty("/dev/tty", prompt)
    except OSError as exc:
        raise ValidationError(
            "A terminal is required for the tenant URL and client ID when --secret-stdin is set"
        ) from exc


def _read_posix_tty(path: str, prompt: str) -> str:
    """Read one line from a terminal device. ``path`` is /dev/tty in production."""
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
    stream = io.TextIOWrapper(
        io.FileIO(fd, "w+"),
        encoding="utf-8",
        errors="replace",
        line_buffering=True,
        write_through=True,
    )
    try:
        stream.write(prompt)
        stream.flush()
        return stream.readline()
    finally:
        stream.close()


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except Exception:
        return False


def _controlling_tty_available() -> bool:
    if os.name == "nt":
        try:
            with open("CONIN$", encoding="utf-8"):
                return True
        except OSError:
            return False
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return False
    os.close(fd)
    return True


def _prompts_available(*, secret_on_stdin: bool) -> bool:
    """True when a human can be prompted. A piped secret must not use stdin for that."""
    if secret_on_stdin:
        return _controlling_tty_available()
    return _stdin_is_tty() or _controlling_tty_available()


def _noninteractive_login_error(*, url: bool, client: bool, secret: bool) -> ValidationError:
    flags: list[str] = []
    if url:
        flags.append("--tenant-url")
    if client:
        flags.append("--client-id")
    if secret:
        flags.append("--secret-stdin")
    if len(flags) == 1:
        listed = flags[0]
    elif len(flags) == 2:
        listed = f"{flags[0]} and {flags[1]}"
    else:
        listed = ", ".join(flags[:-1]) + ", and " + flags[-1]
    return ValidationError(
        f"No terminal is available to prompt for login. Pass {listed}.",
        details={"missing_flags": flags},
    )


def _read_secret(secret_stdin: bool) -> str:
    """Read the client secret from stdin or a hidden prompt. Never from argv."""
    if secret_stdin:
        value = sys.stdin.read()
        if value.endswith("\r\n"):
            value = value[:-2]
        elif value.endswith("\n"):
            value = value[:-1]
        if value.strip() == "":
            raise ValidationError("No client secret was received on stdin")
        return value
    try:
        secret = getpass.getpass("Client secret (not echoed): ")
    except EOFError as exc:
        raise ValidationError("Client secret is required") from exc
    if secret == "":
        raise ValidationError("Client secret is required")
    return secret


def _auth_failure(exc: BenchlingAgentError) -> NoReturn:
    _emit(Envelope.failure(exc))
    raise typer.Exit(int(exc.exit_code)) from None


def _require_env_name(name: str | None, store: EnvironmentConfigStore) -> str:
    names = store.configured_names() if store.environments_path.exists() else []
    if not name:
        raise ValidationError(
            "An environment is required; pass --env NAME",
            details={"available_envs": names},
        )
    if not ENV_NAME.match(name):
        raise invalid_environment_name(name, available=names)
    return name


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


@auth_app.command("login")
@cli_only("Reads a client secret; only a person at a terminal logs in.")
def auth_login(
    env: str | None = typer.Option(None, "--env", "-e", help="Environment name to save."),
    tenant_url: str | None = typer.Option(
        None,
        "--tenant-url",
        help="Tenant URL or bare host. https:// is added when omitted; a trailing /api/v2 or /api/v3 is removed.",
    ),
    client_id: str | None = typer.Option(None, "--client-id", help="App client ID."),
    secret_stdin: bool = typer.Option(
        False,
        "--secret-stdin",
        help="Read the client secret from stdin. It is never accepted as an argument.",
    ),
    protected: bool | None = typer.Option(
        None,
        "--protected/--unprotected",
        help=(
            "Mark the environment protected: changes apply then needs --confirm-env NAME. "
            "Omit to keep the saved setting (new environments are not protected)."
        ),
    ),
) -> None:
    """Save a verified client secret for one environment.

    With --tenant-url, --client-id, and --secret-stdin, login does not need a
    terminal. Otherwise the missing values are prompted when a terminal exists.
    The secret is never accepted as an argument. Nothing is saved unless a
    client-credentials token request succeeds.
    """
    store = EnvironmentConfigStore()
    try:
        name = _require_env_name(env, store)
        url = _blank_to_none(tenant_url)
        client = _blank_to_none(client_id)
        fix_url, fix_client = login_fix_values(store, name, url, client)
        with bind_login_fix(env=name, tenant_url=fix_url, client_id=fix_client):
            Keychain().require()
            missing_url = url is None
            missing_client = client is None
            missing_secret = not secret_stdin
            if (missing_url or missing_client or missing_secret) and not _prompts_available(
                secret_on_stdin=secret_stdin
            ):
                raise _noninteractive_login_error(
                    url=missing_url, client=missing_client, secret=missing_secret
                )
            use_terminal = secret_stdin or not _stdin_is_tty()
            if missing_url:
                url = _prompt("Tenant URL", tty=use_terminal)
            if missing_client:
                client = _prompt("Client ID", tty=use_terminal)
            assert url is not None and client is not None
            build_environment(name, url, client)
            secret = _read_secret(secret_stdin)
            environment = login(
                store,
                Keychain(),
                name=name,
                tenant_url=url,
                client_id=client,
                secret=secret,
                protected=protected,
            )
    except BenchlingAgentError as exc:
        _auth_failure(exc)
    _emit(
        Envelope.success(
            {
                "env": environment.name,
                "tenant_url": environment.base_url,
                "client_id": environment.client_id,
                "credential_source": "keyring",
                "protected": environment.protected,
                "saved": True,
            },
            env=environment.name,
            tenant_url=environment.base_url,
        )
    )


@auth_app.command("logout")
@cli_only("Deletes a saved environment and its secret; a person decides that.")
def auth_logout(
    env: str | None = typer.Option(None, "--env", "-e", help="Environment name to remove."),
) -> None:
    """Remove an environment from environments.json and delete its keychain secret."""
    store = EnvironmentConfigStore()
    try:
        name = _require_env_name(env, store)
        logout(store, Keychain(), name)
    except BenchlingAgentError as exc:
        _auth_failure(exc)
    _emit(Envelope.success({"env": name, "removed": True}, env=name))


def _set_protection(env: str | None, protected: bool) -> None:
    store = EnvironmentConfigStore()
    try:
        name = _require_env_name(env, store)
        environment = store.set_protected(name, protected)
    except BenchlingAgentError as exc:
        _auth_failure(exc)
    _emit(
        Envelope.success(
            {"env": environment.name, "protected": environment.protected},
            env=environment.name,
            tenant_url=environment.base_url,
        )
    )


@auth_app.command("protect")
@cli_only("Protection is set by a person, never by the agent it restricts.")
def auth_protect(
    env: str | None = typer.Option(None, "--env", "-e", help="Environment name to protect."),
) -> None:
    """Mark a saved environment protected.

    `changes apply` then refuses it unless --env names it on the command line and
    --confirm-env repeats the name. Reads are unaffected. No secret is read.
    """
    _set_protection(env, True)


@auth_app.command("unprotect")
@cli_only("Protection is set by a person, never by the agent it restricts.")
def auth_unprotect(
    env: str | None = typer.Option(None, "--env", "-e", help="Environment name to unprotect."),
) -> None:
    """Remove the protected mark from a saved environment."""
    _set_protection(env, False)


@auth_app.command("status")
@command(read_only=True, needs_env=False)
async def auth_status(
    call: Call,
    env: str | None = typer.Option(
        None, "--env", "-e", help="Limit the report to one environment."
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="Request an access token and report the result. The token is not printed or saved.",
    ),
) -> dict[str, Any]:
    """Show configured environments and whether a keychain secret is present.

    The secret is never printed. Without --env, every saved environment is listed.
    --check performs a live token request and does not print or save the token.

    MCP: Call this first to see the environment names every other tool takes.
    Each environment also reports writes_allowed: whether this server was started
    with --allow-writes for it.
    """
    report = await asyncio.to_thread(
        collect_status, EnvironmentConfigStore(), Keychain(), name=env, check=check
    )
    writable = call.writable_envs
    if writable is not None:
        for name, row in report.environments.items():
            row["writes_allowed"] = name in writable
    payload = {"environments": report.environments}
    if report.failed_envs:
        messages = [
            str(report.environments[name]["token_check"]["message"]) for name in report.failed_envs
        ]
        message = (
            messages[0] if len(messages) == 1 else "Token check failed: " + "; ".join(messages)
        )
        raise AuthenticationError(
            message,
            details={"environments": payload["environments"], "failed_envs": report.failed_envs},
        )
    if env and env in report.environments:
        call.meta.update(env=env, tenant_url=report.environments[env]["tenant_url"])
    return payload


def _doctor_failure_message(result: dict[str, Any]) -> str:
    failed = [check for check in result.get("checks", []) if not check.get("ok")]
    if not failed:
        return "Doctor checks failed"
    summary = str(failed[0].get("error") or "Doctor checks failed")
    hint = str(failed[0].get("hint") or "")
    if hint and hint not in summary:
        return f"{summary}. {hint}"
    return summary


@app.command()
@command(read_only=True)
async def doctor(call: Call) -> Any:
    """Check configuration, authentication, API connectivity, and supported edit types.

    A failed check is an authentication_error whose details hold every check.
    """
    result = await call.runtime.service.doctor()
    if isinstance(result, dict) and result.get("ok") is False:
        raise AuthenticationError(_doctor_failure_message(result), details=result)
    return result


_ENTRY_REF_HELP = "Entry ID (etr_…), display ID, or same-tenant entry URL."
_CURSOR_HELP = "next_token from the previous page. Omit it to read the first page."
_LIMIT_HELP = "Page size, from 1 to 100."
_PART_ID_HELP = "v3_document_part id (docpart_…), as listed by entry inspect."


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


@entry_app.command("resolve")
@command(read_only=True)
async def entry_resolve(
    call: Call, reference: str = typer.Argument(..., help=_ENTRY_REF_HELP)
) -> Any:
    """Resolve an entry ID, display ID, or same-tenant URL to its canonical entry.

    web_url is the entry's link in the Benchling web app, or null when Benchling
    returns none.
    """
    return await call.runtime.service.resolve_entry(reference)


@entry_app.command("get")
@command(read_only=True)
async def entry_get(
    call: Call,
    reference: str = typer.Argument(..., help=_ENTRY_REF_HELP),
    full: bool = typer.Option(
        False,
        "--full",
        help=(
            "Return a paged snapshot of parts, tables, and results. "
            "Without it, return entry metadata only."
        ),
    ),
    part_offset: int = typer.Option(
        0, "--part-offset", min=0, help="Document parts to skip with --full. Zero is the first."
    ),
    part_limit: int = typer.Option(
        100, "--part-limit", min=1, help="Most document parts to return with --full."
    ),
    result_offset: int = typer.Option(
        0, "--result-offset", min=0, help="Result records to skip with --full. Zero is the first."
    ),
    result_limit: int = typer.Option(
        100, "--result-limit", min=1, help="Most result records to return with --full."
    ),
    table_row_offset: int = typer.Option(
        0, "--table-row-offset", min=0, help="Rows to skip in each table on the page."
    ),
    table_row_limit: int = typer.Option(
        250, "--table-row-limit", min=1, help="Most rows to return from each table on the page."
    ),
) -> Any:
    """Fetch entry metadata, or with --full a paged snapshot of its structured content.

    web_url is the entry's link in the Benchling web app (V3 webUrl), or null.
    """
    data = await call.runtime.service.get_entry(reference, full=full)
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
    data["pagination"] = {
        "parts": _pagination(part_offset, len(parts), len(all_parts)),
        "results": _pagination(result_offset, len(results), len(all_results)),
        "table_rows": {"offset": table_row_offset, "limit_per_table": table_row_limit},
    }
    return data


@entry_app.command("bulk-get")
@command(read_only=True)
async def entry_bulk_get(
    call: Call,
    entry_ids: list[str] | None = typer.Option(
        None,
        "--id",
        help="Entry ID (etr_…). Repeat for several. Use this or --display-id, not both.",
    ),
    display_ids: list[str] | None = typer.Option(
        None,
        "--display-id",
        help="Entry display ID. Repeat for several. Use this or --id, not both.",
    ),
) -> Any:
    """Fetch entries by ID or display ID, chunking requests at 100 identifiers.

    Each item adds web_url, the entry's Benchling web-app link (V2 webURL), or null.
    """
    return await call.runtime.service.get_entries(entry_ids=entry_ids, display_ids=display_ids)


@entry_app.command("inspect")
@command(read_only=True)
async def entry_inspect(
    call: Call, reference: str = typer.Argument(..., help=_ENTRY_REF_HELP)
) -> Any:
    """Summarize an entry's sections, part IDs, schemas, and tables without full content.

    Part IDs are v3_document_part ids (docpart_…), the ids section get, part get,
    table get, and results rows take. They are not the v2_structured_table ids
    (strtbl_…) that results tables returns. text_boxes lists each fill-in text box
    (part_id, name, full text, submission_status, is_submittable, section).
    lookup_tables lists each lookup table (part_id, name, row_count).
    text_boxes holds only DocumentPartTextBox parts. A labeled area such as
    Comments may instead be a DocumentPartHeader followed by DocumentPartText
    paragraphs; read those with section get or part get.
    """
    return await call.runtime.service.inspect_entry(reference)


@template_app.command("get")
@command(read_only=True)
async def template_get(
    call: Call, template_id: str = typer.Argument(..., help="Entry template ID (tmpl_…).")
) -> Any:
    """Get an entry template and summarize its structure (from V2; V3 has metadata only)."""
    return await call.runtime.service.get_template(template_id)


@template_app.command("list")
@command(read_only=True)
async def template_list(
    call: Call,
    name: str | None = typer.Option(None, "--name", help="Exact entry-template name."),
    limit: int = typer.Option(50, "--limit", min=1, max=100, help=_LIMIT_HELP),
    cursor: str | None = typer.Option(None, "--cursor", help=_CURSOR_HELP),
) -> Any:
    """List one page of entry templates. Pass next_token as --cursor to continue."""
    return await call.runtime.service.list_templates(name=name, limit=limit, cursor=cursor)


@folder_app.command("get")
@command(read_only=True)
async def folder_get(
    call: Call, folder_id: str = typer.Argument(..., help="Folder ID (lib_…).")
) -> Any:
    """Get a folder by folder ID (lib_…)."""
    return await call.runtime.service.get_folder(folder_id)


@users_app.command("list")
@command(read_only=True)
async def users_list(
    call: Call,
    handle: list[str] | None = typer.Option(None, "--handle", help="Exact handle; repeatable."),
    email: list[str] | None = typer.Option(
        None, "--email", help="Exact email; repeatable, max 100."
    ),
    name: str | None = typer.Option(None, "--name", help="Exact user name."),
    name_includes: str | None = typer.Option(None, "--name-includes", help="User name substring."),
    id: list[str] | None = typer.Option(None, "--id", help="User ID (ent_…); repeatable."),
    member_of: list[str] | None = typer.Option(
        None, "--member-of", help="Organization ID; repeatable."
    ),
    limit: int = typer.Option(50, "--limit", min=1, max=100, help=_LIMIT_HELP),
    cursor: str | None = typer.Option(None, "--cursor", help=_CURSOR_HELP),
) -> Any:
    """List one page of visible users using V2 server-side filters."""
    return await listing.list_users(
        call.runtime.api,
        handles=handle,
        emails=email,
        name=name,
        name_includes=name_includes,
        ids=id,
        member_of=member_of,
        limit=limit,
        cursor=cursor,
    )


@users_app.command("get")
@command(read_only=True)
async def users_get(
    call: Call,
    user_id_or_handle: str = typer.Argument(..., help="User ID (ent_…) or exact handle."),
) -> Any:
    """Get one visible user by ID or exact handle."""
    return await listing.get_user(call.runtime.api, user_id_or_handle)


@entry_app.command("list")
@command(read_only=True)
async def entry_list(
    call: Call,
    project: str | None = typer.Option(
        None,
        "--project",
        help="Project ID (src_…). Omit to list entries from every readable project.",
    ),
    folder: str | None = typer.Option(
        None,
        "--folder",
        help="Folder ID (lib_…). The query then uses V2, because V3 entry listing ignores folder.",
    ),
    schema_id: str | None = typer.Option(
        None, "--schema", help="Entry schema ID. Omit to include every schema."
    ),
    name: str | None = typer.Option(
        None,
        "--name",
        help="Exact entry name, not a substring. A comma in the name uses the V2 name parameter.",
    ),
    modified_after: str | None = typer.Option(
        None,
        "--modified-after",
        help=(
            "Inclusive lower bound. A bare YYYY-MM-DD is the start of that UTC day; "
            "a timestamp must include a time zone."
        ),
    ),
    modified_before: str | None = typer.Option(
        None,
        "--modified-before",
        help=(
            "Inclusive upper bound. A bare YYYY-MM-DD is the end of that UTC day; "
            "a timestamp must include a time zone."
        ),
    ),
    creator: list[str] | None = typer.Option(
        None, "--creator", help="Creator user ID (ent_…) or exact handle; repeatable."
    ),
    author: list[str] | None = typer.Option(
        None, "--author", help="Author user ID (ent_…) or exact handle; repeatable."
    ),
    sort: listing.EntrySort | None = typer.Option(
        None,
        "--sort",
        help=(
            "Order: created-desc (newest first), created-asc, modified-desc, modified-asc, "
            "name-asc, or name-desc. The query then uses V2. Omit for Benchling's default, "
            "most recently modified first. A next_token from one sort must not be reused "
            "with another."
        ),
    ),
    limit: int = typer.Option(50, "--limit", min=1, max=100, help=_LIMIT_HELP),
    cursor: str | None = typer.Option(None, "--cursor", help=_CURSOR_HELP),
) -> Any:
    """List one page of entries. --folder or --sort uses V2; the server applies every filter.

    Each row includes web_url, the entry's Benchling web-app link, or null if none.
    The reply's sort is the applied V2 order, such as createdAt:desc, or null.
    """
    return await call.runtime.service.list_entries(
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


@entry_fields_app.command("get")
@command(read_only=True)
async def entry_fields_get(
    call: Call, reference: str = typer.Argument(..., help=_ENTRY_REF_HELP)
) -> Any:
    """Get the schema field values of an entry, by system name."""
    return await call.runtime.service.get_entry_fields(reference)


@section_app.command("get")
@command(read_only=True)
async def section_get(
    call: Call,
    reference: str = typer.Argument(..., help=_ENTRY_REF_HELP),
    section: str = typer.Argument(
        ..., help="Section part id (docpart_…) from entry inspect, or a unique section title."
    ),
    part_offset: int = typer.Option(
        0, "--part-offset", min=0, help="Parts in the section to skip. Zero is the first."
    ),
    part_limit: int = typer.Option(
        100, "--part-limit", min=1, help="Most parts in the section to return."
    ),
    table_row_offset: int = typer.Option(
        0, "--table-row-offset", min=0, help="Rows to skip in each table in the section."
    ),
    table_row_limit: int = typer.Option(
        250, "--table-row-limit", min=1, help="Most rows to return from each table in the section."
    ),
) -> Any:
    """Get one section of an entry by stable part ID or a unique section title, paged.

    text_boxes and lookup_tables summarize the text boxes and lookup tables among
    the returned parts, as in entry inspect. A labeled area built from a header
    and text paragraphs, rather than a text box, comes back as those parts, in
    document order, with empty paragraphs kept.
    """
    data = await call.runtime.service.get_section(reference, section)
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


@part_app.command("get")
@command(read_only=True)
async def part_get(
    call: Call,
    reference: str = typer.Argument(..., help=_ENTRY_REF_HELP),
    part_id: str = typer.Argument(..., help=_PART_ID_HELP),
    row_offset: int = typer.Option(
        0, "--row-offset", min=0, help="Table rows to skip when the part is a table."
    ),
    row_limit: int = typer.Option(
        250, "--row-limit", min=1, help="Most table rows to return when the part is a table."
    ),
) -> Any:
    """Get one document part of an entry by part ID, with its available detail.

    Reads only that part (parts/items with id.anyOf), not a full entry snapshot,
    and falls back to the snapshot if Benchling rejects the filter. For an
    unstructured, results, or lookup table, detail holds its columns and a page of
    rows. A text box adds text_box: name, text, formats, links, mentions,
    submission_status, and is_submittable.
    """
    data = await call.runtime.service.get_part(reference, part_id)
    if data.get("detail"):
        data["detail"] = _page_table(data["detail"], row_offset, row_limit)
    return data


@table_app.command("get")
@command(read_only=True)
async def table_get(
    call: Call,
    part_id: str = typer.Argument(
        ...,
        help=(
            "v3_document_part id (docpart_…) of an unstructured table, from entry inspect. "
            "Not a strtbl_ id."
        ),
    ),
    row_offset: int = typer.Option(
        0, "--row-offset", min=0, help="Table rows to skip. Zero is the first row."
    ),
    row_limit: int = typer.Option(250, "--row-limit", min=1, help="Most table rows to return."),
) -> Any:
    """Get a page of an unstructured table by its v3_document_part id (docpart_…)."""
    table = await call.runtime.service.get_table(part_id)
    return _page_table(table, row_offset, row_limit)


@schema_app.command("get")
@command(read_only=True)
async def schema_get(
    call: Call,
    schema_id: str = typer.Argument(
        ...,
        help=(
            "Schema ID. es_… is read as an entity schema, assaysch_… as a result "
            "schema, runsch_… as a run schema, and any other id as an entry schema."
        ),
    ),
    field_offset: int = typer.Option(
        0, "--field-offset", min=0, help="Field definitions to skip. Zero is the first."
    ),
    field_limit: int = typer.Option(
        250, "--field-limit", min=1, help="Most field definitions to return."
    ),
) -> Any:
    """Get an entry, entity, result, or run schema and a page of its field definitions.

    Dropdown fields include the dropdown and its options.
    """
    data = await call.runtime.service.get_schema(schema_id)
    fields = data["field_definitions"]
    page = fields[field_offset : field_offset + field_limit]
    data["field_definitions"] = page
    data["pagination"] = _pagination(field_offset, len(page), len(fields))
    return data


@schema_app.command("find")
@command(read_only=True)
async def schema_find(
    call: Call,
    name: str = typer.Argument(..., help="Exact, case-sensitive schema name."),
    kind: str | None = typer.Option(
        None, "--kind", help="entry, entity, result, or run. Omit to search all kinds."
    ),
) -> Any:
    """Find one schema by exact name and return its field definitions and options."""
    return await call.runtime.service.find_schema(name, kind=kind)


@schema_app.command("list")
@command(read_only=True)
async def schema_list(
    call: Call,
    kind: str | None = typer.Option(
        None, "--kind", help="entry, entity, result, or run. Omit to list all four, in that order."
    ),
    name: str | None = typer.Option(None, "--name", help="Exact, case-sensitive schema name."),
    limit: int = typer.Option(50, "--limit", min=1, max=100, help=_LIMIT_HELP),
    cursor: str | None = typer.Option(None, "--cursor", help=_CURSOR_HELP),
) -> Any:
    """List entry, entity, result, or run schemas. Follow next_token to see the rest."""
    return await call.runtime.service.list_schemas(kind=kind, name=name, limit=limit, cursor=cursor)


@container_app.command("get")
@command(read_only=True)
async def container_get(
    call: Call,
    container_id: str = typer.Argument(..., help="Inventory container ID (con_…)."),
    location: bool = typer.Option(
        False,
        "--location",
        help="Also follow parentStorageId up to the top and return location_path.",
    ),
) -> Any:
    """Get an inventory container by container ID (con_…).

    --location adds location_path, from the container's parent up to the top.
    Each item has id, kind (well, position, plate, box or location), name,
    barcode and schema_id. A parentStorageId of loc_…, box_… or plt_… is read
    with V2 Get location, Get box or Get plate, one read per level; a
    coordinate such as plt_…:A1 adds the well (or box position) before its
    plate or box. An unknown ID prefix ends the path with kind null. Reading
    stops after 10 levels, a guard against cycles, and location_truncated is
    then true.
    """
    return await call.runtime.service.get_container(container_id, location=location)


@container_app.command("find")
@command(read_only=True)
async def container_find(
    call: Call,
    barcodes: list[str] | None = typer.Option(
        None,
        "--barcode",
        help=(
            "Exact container barcode. Repeat for several; one value holds one barcode "
            "(no commas). Duplicates are dropped and order is kept."
        ),
    ),
    name: str | None = typer.Option(None, "--name", help="Exact container name."),
    contents: list[str] | None = typer.Option(
        None,
        "--contents",
        help=(
            "Entity ID a container holds (sent as storageContentsIds). Repeat for "
            "several; one value holds one ID (no commas)."
        ),
    ),
    registry_ids: list[str] | None = typer.Option(
        None,
        "--registry-id",
        help=(
            "Entity registry ID, resolved to its entity in --registry. Repeat for "
            "several; one value holds one ID (no commas)."
        ),
    ),
    registry: str | None = typer.Option(
        None,
        "--registry",
        help="Registry ID (src_…) for --registry-id. Omit when the tenant has one registry.",
    ),
    in_storage: str | None = typer.Option(
        None,
        "--in",
        help="Location, box or plate ID (loc_…, box_…, plt_…); sent as ancestorStorageId.",
    ),
    limit: int = typer.Option(
        50,
        "--limit",
        min=1,
        max=1000,
        help=(
            "Page size, from 1 to 100, for --name or one --barcode. With --contents, "
            "--registry-id or --in: most containers to return, from 1 to 1000."
        ),
    ),
    cursor: str | None = typer.Option(
        None,
        "--cursor",
        help=_CURSOR_HELP + " Only for --name or one --barcode.",
    ),
) -> Any:
    """Find containers by barcode (repeatable), name, contents, registry ID or storage.

    Give exactly one of --barcode, --name, --contents or --registry-id, or --in
    on its own. --in combines with --name, --contents and --registry-id.

    One --barcode, or --name, returns one page as items and next_token. Several
    --barcode values return requested, found, invalid_barcodes,
    missing_barcodes (valid, but no container matched) and empty_containers
    (found with no contents). Each found item has barcode, container_id,
    schema_id, archived, parent_storage_id, and contents with entity_id,
    entity_registry_id and batch_id. The barcodes are sent to V2 GET
    /containers 100 per request and every page is read, so --limit and
    --cursor do not apply. Benchling answers an invalid barcode with a 400 that
    lists invalidBarcodes ("returns a 400 error that includes a list of which
    barcodes are invalid", Benchling docs, List containers). Those barcodes are
    reported, not failed, and the rest of that chunk is read again once. One
    --barcode follows the same rule: its page adds invalid_barcodes, and an
    invalid barcode gives items [] with a hint and exits 0. Only bad input (an
    empty value, a comma inside one value) is a validation_error.

    --contents, --registry-id and --in return found (the same items) and
    truncated, reading every page up to --limit containers (default 50, at
    most 1000). Entity IDs are sent as storageContentsIds ("Restricts results
    to those that hold containers with at least one of the specified
    entities", List containers) 100 per request, and --in as
    ancestorStorageId ("Restricts results to those located in the specified
    inventory"). --registry-id values are resolved with V2 Bulk get registered
    entities in --registry, or in the tenant's only registry from V2 List
    registries; with several, the error lists their id and name. The reply
    adds registry, entities (registry_id, entity_id, name, schema_id) and
    unregistered_ids (IDs the registry did not return).

    MCP: barcodes, contents and registry_ids are lists; one barcode keeps the
    one-page reply.
    """
    return await call.runtime.service.find_containers(
        barcode=barcodes or None,
        name=name,
        contents=contents or None,
        registry_ids=registry_ids or None,
        registry=registry,
        in_storage=in_storage,
        limit=limit,
        cursor=cursor,
    )


@container_schema_app.command("list")
@command(read_only=True)
async def container_schema_list(
    call: Call,
    limit: int = typer.Option(50, "--limit", min=1, max=100, help=_LIMIT_HELP),
    cursor: str | None = typer.Option(None, "--cursor", help=_CURSOR_HELP),
) -> Any:
    """List one page of container schemas and their field definitions."""
    return await call.runtime.service.list_container_schemas(limit=limit, cursor=cursor)


@results_app.command("list")
@command(read_only=True)
async def results_list(
    call: Call,
    entry: str | None = typer.Option(
        None,
        "--entry",
        help="Entry ID (etr_…), display ID, or URL. Omit to list results from every entry.",
    ),
    schema_id: str | None = typer.Option(
        None,
        "--schema",
        help="Result schema ID (assaysch_…). Omit to include every result schema.",
    ),
    result_ids: list[str] | None = typer.Option(
        None,
        "--id",
        help=(
            "Result id to list: a V3 result id (result_…) or a V2 assay result UUID. "
            "Repeat for several, up to 100."
        ),
    ),
    page_size: int = typer.Option(
        100, "--page-size", min=1, max=100, help="Result records per page, from 1 to 100."
    ),
    cursor: str | None = typer.Option(None, "--cursor", help=_CURSOR_HELP),
    include_pending: bool = typer.Option(
        False,
        "--include-pending",
        help=(
            "With --entry: add a pending block with the still-pending results of this "
            "home's applied upload plans for the entry, which entry filters miss."
        ),
    ),
    pending_created_after: str | None = typer.Option(
        None,
        "--pending-created-after",
        help=(
            "With --include-pending: RFC 3339 time, e.g. 2026-11-19T00:00:00Z; also read "
            "pending results of each results table's schema created at or after it, on any entry."
        ),
    ),
) -> Any:
    """List one explicit page of result records, optionally filtered by entry, schema, or id.

    Records come from V3 GET /result/items. Each item's id is its V3 result id
    (result_…); v3_id repeats it and v2_id is its V2 assay result UUID, or null when
    Benchling does not return it. --id takes either namespace; a V2 UUID that cannot
    be mapped is listed in not_found with id_namespace and lookup. results get and
    results pending --id take either id too.

    Pending results have no entry until a person accepts them, so --entry does not
    list them. --include-pending (needs --entry) adds pending: the still-pending
    records of every applied result upload plan for the entry in this home, read as
    results pending --entry reads them and kept when they match --schema and --id.
    --pending-created-after T also reads pending results of the result schema of
    each results table on the entry created at or after T (V2 GET /assay-results by
    schemaId and createdAt.gte, keeping records with no entryId). Benchling ties
    those to no entry or table, so they may come from another entry. pending has
    sources (this_home, and schema_window or null), plans, count, items (at most
    --page-size, in the results pending item shape: id is the V2 UUID; each has
    source this_home or schema_window, deduplicated by V2 id with this_home kept),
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
    page = await call.runtime.service.list_results_by_any_id(
        entry=entry,
        schema_id=schema_id,
        result_ids=result_ids or None,
        page_size=page_size,
        cursor=cursor,
    )
    if include_pending:
        assert entry is not None
        page["pending"] = await call.runtime.planner.results_list_pending(
            entry,
            schema_id=schema_id,
            result_ids=result_ids or None,
            limit=page_size,
            created_after=pending_created_after,
        )
    return page


_MAX_PAGES_HELP = f"Most pages of 100 results to scan per source, from 1 to {MAX_PAGES_LIMIT} (default {DEFAULT_MAX_PAGES})."


@results_app.command("find")
@command(read_only=True, mcp_params={"max_pages": mcp_integer(_MAX_PAGES_HELP)})
async def results_find(
    call: Call,
    schema: str = typer.Option(
        ...,
        "--schema",
        help="Result schema ID (assaysch_…) or exact result schema name. Required.",
    ),
    where: list[str] | None = typer.Option(
        None,
        "--where",
        help=(
            "FIELD=VALUE; repeatable, all must match. FIELD is a field display name, "
            "system name, or field-definition id. Matched client-side, exactly as text."
        ),
    ),
    created_after: str | None = typer.Option(
        None,
        "--created-after",
        help="RFC 3339 time, e.g. 2026-11-19T00:00:00Z; results created at or after it.",
    ),
    created_before: str | None = typer.Option(
        None,
        "--created-before",
        help="RFC 3339 time; results created at or before it.",
    ),
    project: str | None = typer.Option(
        None, "--project", help="Project ID. Keeps only results in that project."
    ),
    creator: list[str] | None = typer.Option(
        None,
        "--creator",
        help="Creator user ID (ent_…) or exact handle; repeatable, any of them.",
    ),
    max_pages: int = typer.Option(
        DEFAULT_MAX_PAGES,
        "--max-pages",
        min=1,
        max=MAX_PAGES_LIMIT,
        help=_MAX_PAGES_HELP,
    ),
    cursor: str | None = typer.Option(
        None, "--cursor", help="next_token from a scan that stopped at --max-pages."
    ),
) -> Any:
    """Find results of one schema by field value across entries, grouped by entry.

    Answers "which entries hold this run or tube?". Benchling has no server-side
    filter on a text field value, so the scan sends the filters V3 GET /result/items
    supports (schema, created time, project, creator), reads pages of 100 results
    oldest first, and matches each --where FIELD=VALUE locally. A value matches when
    it is exactly VALUE as text; a link field matches on the linked id; a
    multi-value field matches when any value does. Without --where every result the
    filters keep is returned.

    entries lists one group per entry, in the order first matched, each with
    entry_id, matched, and results. A pending result has no entry until a person
    accepts it, so pending results are listed under pending and each result has
    status (accepted or pending) and pending. Each result has id and v3_id (the V3
    result_… id, or its V2 UUID if a V2 pending result has no v3Id), entry_id,
    created_at, creator_id, project_id, and matched_fields, the value of each
    --where field under its display name. Archived results are
    skipped and counted in archived_skipped.

    The scan reads at most --max-pages pages per source. When Benchling has more
    results after
    that, complete is false, truncated is true, next_token is set, and limit_note
    says the scan was cut short; continue with --cursor NEXT_TOKEN, raise
    --max-pages, or narrow the filters. An unknown --where field is a
    validation_error listing the schema's fields. Reads only.
    """
    return await find_results(
        call.runtime.service,
        schema=schema,
        where=where,
        created_after=created_after,
        created_before=created_before,
        project=project,
        creator=creator,
        max_pages=max_pages,
        cursor=cursor,
    )


@results_app.command("get")
@command(read_only=True)
async def results_get(
    call: Call,
    result_id: str = typer.Argument(
        ...,
        help=(
            "Result id: a V3 result id (result_…) or a V2 assay result UUID, "
            "as results list, results pending, and changes status return."
        ),
    ),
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
    service = call.runtime.service
    return await check_result_tables(service, await service.get_result_by_any_id(result_id))


@blob_app.command("get")
@command(read_only=True)
async def blob_get(
    call: Call,
    blob_id: str = typer.Argument(
        ...,
        help=("V2 blob UUID or V3 attachment_… ID, not a docpart_… attachment part ID."),
    ),
) -> Any:
    """Get metadata for a blob UUID or attachment_… ID. Nothing is downloaded."""
    return await call.runtime.service.get_blob(blob_id)


@blob_app.command("download")
@command(read_only=False)
async def blob_download(
    call: Call,
    blob_id: str = typer.Argument(..., help="V2 blob UUID or V3 attachment_… ID."),
    output: str = typer.Option(..., "--output", "-o", help="Local output file path."),
    expect_sha256: str | None = typer.Option(
        None, "--expect-sha256", help="Expected SHA-256 hex digest."
    ),
    expect_md5: str | None = typer.Option(None, "--expect-md5", help="Expected MD5 hex digest."),
    expect_size: int | None = typer.Option(
        None, "--expect-size", min=0, help="Expected size in bytes."
    ),
    compare: str | None = typer.Option(None, "--compare", help="Local reference file to compare."),
    force: bool = typer.Option(False, "--force", help="Replace an existing output file."),
) -> Any:
    """Download a blob UUID or attachment_… ID to a file and report size and hashes.

    Compare against caller-supplied expectations or a local reference file.
    Without expectations the summary says verified is false. An existing output
    is kept unless --force is given. Benchling is only read.
    """
    return await download_blob(
        call.runtime.service,
        blob_id,
        output,
        expect_sha256=expect_sha256,
        expect_md5=expect_md5,
        expect_size=expect_size,
        compare=compare,
        force=force,
    )


@results_app.command("tables")
@command(read_only=True)
async def results_tables(
    call: Call,
    reference: str = typer.Argument(..., help=_ENTRY_REF_HELP),
    offset: int = typer.Option(
        0, "--offset", min=0, help="Result tables to skip. Zero is the first."
    ),
    limit: int = typer.Option(
        100, "--limit", min=1, max=100, help="Most result tables to return, from 1 to 100."
    ),
    counts: bool = typer.Option(
        True,
        "--counts/--no-counts",
        help=(
            "Add part_id, row_count, used_rows, submission_status and placeholder_rows "
            "from one V3 parts listing, as results capacity reports them. When off, "
            "only the V2 entry is read."
        ),
    ),
    name_prefix: str | None = typer.Option(
        None,
        "--name-prefix",
        help="Keep only tables whose name starts with this text (exact, case-sensitive).",
    ),
    where: list[str] | None = typer.Option(
        None,
        "--where",
        help=(
            "FIELD=VALUE; repeatable, all must match. FIELD is a column display name, "
            "system name, or field-definition id. Adds matching_rows per table."
        ),
    ),
) -> Any:
    """Discover explicit V2 result-table IDs and assigned schemas on one entry.

    Each table_id is a v2_structured_table id (strtbl_…), not a v3_document_part
    id (docpart_…). results rows maps it with --entry; table get does not take it.

    Run it before a results plan. The results table must exist in the entry
    before results can be written to it. When no table has the result schema,
    create one first with a document plan that inserts a results_table part.

    By default each table also gets part_id (docpart_…), row_count, used_rows,
    submission_status and placeholder_rows, read from one GET
    /entry/{id}/parts/items listing instead of a full entry inspect. These are
    the numbers results capacity reports (same helper). placeholder_rows is 1
    when the only row is the empty UNSUBMITTED row of a new table, and
    used_rows is row_count minus placeholder_rows. A table no single part
    matches gets null counts and count_note.

    --where reads every row of each selected table and adds matching_rows and
    rows_scanned per table, and rows_scanned in total. The filter is
    client-side: Benchling has no server-side filter on text field values.
    A cell matches when its value is exactly VALUE as text; a link cell matches
    on the linked id. A table without FIELD gets matching_rows null and
    where_note; a FIELD no table has is a validation_error listing the available
    names. Pending results are not table rows and are not counted; use
    results pending for them. Reads only.

    CLI: Export it with ``export --kind results-table --part TABLE_ID --entry ENTRY``.

    MCP: Export it with the export tool: kind results-table, part_id TABLE_ID, and entry.
    """
    conditions = parse_where(where)
    if conditions and not counts:
        raise ValidationError("--where needs counts; drop --no-counts")
    service = call.runtime.service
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


@results_app.command("rows")
@command(read_only=True)
async def results_rows(
    call: Call,
    part_id: str = typer.Argument(
        ...,
        help=(
            "Results table id: a v3_document_part id (docpart_…) from entry inspect, "
            "or a v2_structured_table id (strtbl_…) from results tables with --entry."
        ),
    ),
    entry: str | None = typer.Option(
        None,
        "--entry",
        help=(
            "Entry ID (etr_…), display ID, or URL holding the table. "
            "Required with a strtbl_ id; not used with a docpart_ id."
        ),
    ),
    limit: int = typer.Option(50, "--limit", min=1, max=100, help=_LIMIT_HELP),
    cursor: str | None = typer.Option(None, "--cursor", help=_CURSOR_HELP),
    where: list[str] | None = typer.Option(
        None,
        "--where",
        help=(
            "FIELD=VALUE; repeatable, all must match. FIELD is a column display name, "
            "system name, or field-definition id. Keeps only matching rows of this page "
            "(where_scope: page); use results tables --where for whole-table counts."
        ),
    ),
) -> Any:
    """Read one page of rows from a results table.

    Rows come from GET /document-part-results-table/{id}/rows/items, which takes a
    v3_document_part id (docpart_…). A strtbl_ id from results tables is mapped
    to the matching part on the --entry entry, and the response adds table_id and
    listed_id_namespace. It is a validation_error when --entry is missing or no
    single part matches. Pass the previous next_token with --cursor.

    Each row linked to a result is compared with that result record, column by
    column through fieldDefinitionApiId. SUBMITTED and UNEVALUATED rows are
    compared; archived, UNSUBMITTED and HAS_UNSUBMITTED_CHANGES rows are skipped,
    since they may hold an unsaved edit. A row whose cell disagrees
    carries warning and stale_cells, and the page carries warnings: the notebook
    cell is stale, so ask the person to use Re-sync table in the Benchling UI,
    which the API cannot do. stale_check counts compared and stale rows. Reads only.

    --where keeps only the rows of this page that match, and adds scanned (rows
    read) and matched; next_token still pages the underlying table. The filter is
    page-scoped: the reply has where_scope "page" and complete (false while a
    next page exists, with where_scope_note); for whole-table counts use
    results tables ENTRY --where, which reads every row. The filter
    is client-side: Benchling has no server-side filter on text field values.
    A cell matches when its value is exactly VALUE as text; a link cell matches
    on the linked id. An unknown FIELD is a validation_error listing the
    available names. Pending results are not table rows, so this command leaves
    them out and takes no pending option. After a push, see them with
    results list --include-pending or results pending (each given the entry),
    results diff --include-pending, or results verify --payload FILE.
    """
    conditions = parse_where(where)
    service = call.runtime.service
    page = await service.list_results_table_rows(part_id, entry=entry, limit=limit, cursor=cursor)
    if conditions:
        page = await filter_page(service, page, conditions)
    return await annotate_rows(service, page)


@results_app.command("pending")
@command(read_only=True)
async def results_pending(
    call: Call,
    entry: str | None = typer.Option(
        None,
        "--entry",
        help=(
            "Entry ID (etr_…), display ID, or URL. Reads back the records of every "
            "applied result upload plan for that entry in this home."
        ),
    ),
    plan_id: str | None = typer.Option(
        None,
        "--plan",
        help="Applied result upload plan ID in this home, or a portable plan JSON file.",
    ),
    result_ids: list[str] | None = typer.Option(
        None,
        "--id",
        help=(
            "Result id: a V2 assay result UUID (read 200 per request) or a V3 "
            "result id (result_…). Repeat to read several; namespaces may be mixed."
        ),
    ),
    schema_id: str | None = typer.Option(
        None, "--schema", help="Result schema ID (assaysch_…). Needs --created-after."
    ),
    created_after: str | None = typer.Option(
        None,
        "--created-after",
        help="RFC 3339 time, e.g. 2026-11-19T00:00:00Z; results created at or after it. Used with --schema.",
    ),
    limit: int = typer.Option(50, "--limit", min=1, max=100, help="Rows to list, from 1 to 100."),
    cursor: str | None = typer.Option(
        None, "--cursor", help="next_token from the previous page (--schema only)."
    ),
) -> Any:
    """Read back results, including pending ones, and mark each pending, accepted, or archived.

    Pending results have no entry until a person reviews and accepts them in
    Benchling, so listing results by entry does not find them. Pass
    exactly one of --entry, --plan, --id, or --schema with --created-after. Relay
    next_step. Reads only.

    --entry is answered from this home's plans and journals, not by Benchling:
    Benchling has no API filter for pending results by entry, and its result
    lists leave a pending result's entry empty until it is accepted. It reads
    back every applied result upload plan (not result updates, and not plans
    that were never applied or failed) whose entry matches, newest first, and
    lists each under plans with plan_id, applied_at, and record_count. Plans
    applied from another home are not known; read those with --plan BUNDLE.json
    or with --schema and --created-after.

    Each item has id and v2_id (the V2 assay result UUID) and v3_id (result_…).
    A V3 id is read with V3 GET /result/{id} and matched to its V2 record; it is
    never sent to the V2 assayResultIds filter. Each id not found is listed in
    not_found, and in not_found_details with id_namespace and lookup.
    """
    return await call.runtime.planner.read_back_results(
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


_RESULTS_PAYLOAD = McpParam(
    annotation=Annotated[Any, WithJsonSchema({"type": ["object", "array"]})],
    description=(
        "The JSON body an SDK client sent to V2 POST /assay-results:bulk-create, as a "
        "JSON object: assayResults (each with schemaId, fields, and optional id) and "
        "optional tableId. A list of result objects, or a list of such bodies, also "
        "works. Use instead of plan_id, with result_ids or created_after. Nothing is "
        "saved, and only counts and field names are echoed back."
    ),
    convert=_mcp_payload,
)


@results_app.command("verify")
@command(read_only=True, mcp_params={"payload": _RESULTS_PAYLOAD})
async def results_verify(
    call: Call,
    plan_id: str | None = typer.Argument(
        None,
        help=(
            "Applied result upload plan ID in this home, or a portable plan JSON file. "
            "Omit it with --payload."
        ),
    ),
    payload: str | None = typer.Option(
        None,
        "--payload",
        help=(
            "JSON file of the body an SDK client sent to POST /assay-results:bulk-create, "
            "or '-' for stdin. Use instead of plan_id."
        ),
    ),
    result_ids: list[str] | None = typer.Option(
        None,
        "--id",
        help=(
            "With --payload: id of a created result, a V2 assay result UUID or a V3 "
            "result id (result_…). Repeat for each; namespaces may be mixed."
        ),
    ),
    created_after: str | None = typer.Option(
        None,
        "--created-after",
        help=(
            "With --payload and no --id: RFC 3339 time, e.g. 2026-11-19T00:00:00Z; "
            "reads results of each payload schema created at or after it."
        ),
    ),
    created_before: str | None = typer.Option(
        None,
        "--created-before",
        help="With --created-after: RFC 3339 time; results created at or before it.",
    ),
    entry: str | None = typer.Option(
        None,
        "--entry",
        help=(
            "With --payload: entry ID (etr_…), display ID, or URL. Drops accepted "
            "results of other entries; pending results have no entry and are kept."
        ),
    ),
    sample: int = typer.Option(
        20, "--sample", min=1, max=200, help="Rows to list per category, from 1 to 200."
    ),
) -> Any:
    """Diff a result upload plan, or an SDK upload payload, against the records Benchling created.

    Compares planned fields by system name and reports matched, mismatched,
    missing, and extra rows, and which rows are still pending review. Reads only.
    The plan's record ids may be V2 assay result UUIDs or V3 result ids (result_…).
    Each row reports result_id and v2_id (the V2 UUID) and v3_id (result_…), so
    either id can be passed to results get or results pending --id.

    Pass exactly one of plan_id or --payload. A payload is the JSON body an SDK
    client sent to V2 POST /assay-results:bulk-create (assayResults, each with
    schemaId, fields, and an optional client id, plus an optional tableId; at most
    4000 results per body), a list of result objects, or a list of bodies. The
    same diff runs: rows are grouped by schemaId and plan_row_index counts payload
    rows from 0 across bodies. Records are read with --id (V2 or V3 ids, mixed) or,
    for each payload schema, with V2 GET /assay-results created at or after
    --created-after (and at or before --created-before); that list has no entry
    filter. --entry drops accepted records of other entries but keeps pending ones,
    because a pending result has no entry until it is accepted. A row with a client
    id is paired with that record first. source has mode payload and the lookup.
    Nothing is saved, and only counts and field names of the payload are echoed back.

    MCP: payload is the request body as a JSON object (or array), not a file path.
    """
    if (plan_id is None) == (payload is None):
        raise ValidationError("Pass exactly one of plan_id or --payload")
    if plan_id is not None:
        if result_ids or any(value is not None for value in (created_after, created_before, entry)):
            raise ValidationError(
                "--id, --created-after, --created-before, and --entry apply only with --payload"
            )
        return await call.runtime.planner.verify_results(plan_id, sample=sample)
    body = _read_json(payload, "--payload") if isinstance(payload, str) else payload
    return await call.runtime.planner.verify_payload(
        body,
        result_ids=result_ids or None,
        created_after=created_after,
        created_before=created_before,
        entry=entry,
        sample=sample,
    )


@results_app.command("diff")
@command(read_only=True, cli_only=("output", "file_format", "overwrite"))
async def results_diff(
    call: Call,
    left: str = typer.Option(
        ...,
        "--left",
        help=(
            "Left side: entry ID (etr_…), display ID, or same-tenant URL, optionally "
            "followed by :RUN_VALUE to compare only that run's rows."
        ),
    ),
    right: str = typer.Option(
        ...,
        "--right",
        help=(
            "Right side, in the same form as --left. It may be the same entry "
            "with a different run value."
        ),
    ),
    run_field: str | None = typer.Option(
        None,
        "--run-field",
        help=(
            "Field holding the run value: display name, system name, or field-definition "
            "id. Required when a side has :RUN_VALUE. Matched like results rows --where."
        ),
    ),
    table: list[str] | None = typer.Option(
        None, "--table", help="Exact results-table name to compare; repeatable. Default: all."
    ),
    key: str | None = typer.Option(
        None,
        "--key",
        help=(
            "Field or comma-separated fields that pair rows. A link field keys on its "
            "linked id, or its barcode with --resolve-barcodes. Default: row position."
        ),
    ),
    fields: list[str] | None = typer.Option(
        None,
        "--fields",
        help="Field to compare; repeatable. Default: every column except the run field.",
    ),
    resolve_barcodes: bool = typer.Option(
        False,
        "--resolve-barcodes",
        help="Read container barcodes (100 ids per call) and show them next to container ids.",
    ),
    compare_blobs: bool = typer.Option(
        False,
        "--compare-blobs",
        help="Compare attachment cells by downloaded SHA-256 instead of by id. Downloads.",
    ),
    sample: int = typer.Option(
        20, "--sample", min=1, max=200, help="Rows to list per category, from 1 to 200."
    ),
    output: str | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Write every difference to this file. An existing file is kept unless --overwrite.",
    ),
    file_format: str | None = typer.Option(
        None, "--format", help="File format with --output: json or csv."
    ),
    overwrite: bool = typer.Option(
        False, "--overwrite", help="Replace the --output file if it already exists."
    ),
    include_pending: bool = typer.Option(
        False,
        "--include-pending",
        help=(
            "Also compare the still-pending results of this home's applied upload plans "
            "for each entry, as rows of the table they were uploaded to."
        ),
    ),
    pending_created_after: str | None = typer.Option(
        None,
        "--pending-created-after",
        help=(
            "With --include-pending: RFC 3339 time, e.g. 2026-11-19T00:00:00Z; also read "
            "pending results of each results table's schema created at or after it, on any entry."
        ),
    ),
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
    text-value filter, so run values select rows locally. Reads only.

    Pending (unaccepted) results are not table rows. --include-pending adds them:
    the still-pending records of every applied result upload plan for each entry
    in this home, read as results pending --entry reads them, become rows of the
    table they were uploaded to, numbered after its rows and filtered by the run
    value like them. Each such row has pending true and result_id (v3 id), changed
    fields add left_pending or right_pending, counts add pending_left and
    pending_right, and pending gives per side plans, pending, attached,
    not_attached, and not_found. Plans applied from another home are not known.

    --pending-created-after T (needs --include-pending) also reads pending results
    of each results table's schema created at or after T on any entry (source
    schema_window; this_home rows are marked this_home and win on the same V2 id).
    Benchling ties these to no entry or table: one goes to the only table on that
    side with its schema, and with two or more it is listed in pending_unplaced
    with a warning.

    CLI: --output FILE --format json|csv writes every difference to a file, like
    export, and adds its path, row count, and SHA-256 checksum to the reply.
    """
    return await diff_results(
        call.runtime.service,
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
        pending=call.runtime.planner.entry_pending_results if include_pending else None,
        pending_created_after=pending_created_after,
    )


@insights_dashboards_app.command("list")
@command(read_only=True, mcp_params={"limit": mcp_integer(_LIMIT_HELP)})
async def insights_dashboards_list(
    call: Call,
    name: str | None = typer.Option(
        None, "--name", help="Exact dashboard name, case-insensitive, not a substring."
    ),
    creator: list[str] | None = typer.Option(
        None, "--creator", help="Creator user ID; repeatable, max 100."
    ),
    limit: int = typer.Option(50, "--limit", min=1, max=100, help=_LIMIT_HELP),
    cursor: str | None = typer.Option(None, "--cursor", help=_CURSOR_HELP),
) -> Any:
    """List one page of Insights SQL dashboards, without their blocks.

    Reads are definitions only: no query is run. Use insights dashboards get to read a
    dashboard's blocks and their SQL.
    """
    return await insights.list_dashboards(
        call.runtime.api, name=name, creator=creator, limit=limit, cursor=cursor
    )


@insights_dashboards_app.command("get")
@command(read_only=True)
async def insights_dashboards_get(
    call: Call,
    dashboard_id: str = typer.Argument(
        ..., help="SQL dashboard ID, from insights dashboards list."
    ),
) -> Any:
    """Get one Insights SQL dashboard with every block and each block's SQL.

    Blocks are ordered by their index. This returns definitions only; the SQL is not run
    and no query results are returned.
    """
    return await insights.get_dashboard(call.runtime.api, dashboard_id)


@insights_blocks_app.command("get")
@command(read_only=True)
async def insights_blocks_get(
    call: Call,
    block_id: str = typer.Argument(
        ..., help="SQL dashboard block ID, from insights dashboards get."
    ),
) -> Any:
    """Get one Insights SQL dashboard block and its SQL. The SQL is not run."""
    return await insights.get_block(call.runtime.api, block_id)


@insights_views_app.command("list")
@command(read_only=True, mcp_params={"limit": mcp_integer(_LIMIT_HELP)})
async def insights_views_list(
    call: Call,
    limit: int = typer.Option(50, "--limit", min=1, max=100, help=_LIMIT_HELP),
    cursor: str | None = typer.Option(None, "--cursor", help=_CURSOR_HELP),
) -> Any:
    """List one page of custom warehouse views, without their SQL.

    Each row includes exists_in_warehouse, which Benchling updates asynchronously and
    which can be briefly out of date. Use insights views get to read a view's SQL.
    """
    return await insights.list_views(call.runtime.api, limit=limit, cursor=cursor)


@insights_views_app.command("get")
@command(read_only=True)
async def insights_views_get(
    call: Call,
    view_id: str = typer.Argument(..., help="Custom warehouse view ID, from insights views list."),
) -> Any:
    """Get one custom warehouse view, its SQL, and whether it exists in the warehouse.

    exists_in_warehouse is updated asynchronously, so it can be briefly out of date.
    This returns the definition only; the SQL is not run.
    """
    return await insights.get_view(call.runtime.api, view_id)


@app.command("export")
@command(read_only=False)
async def export_data(
    call: Call,
    kind: str = typer.Option(
        ..., "--kind", help="What to export: table, results-table, or assay-results."
    ),
    output: str = typer.Option(
        ...,
        "--output",
        "-o",
        help="Local file path to write. An existing file is kept unless --overwrite is set.",
    ),
    format: str = typer.Option(..., "--format", help="File format: json or csv."),
    overwrite: bool = typer.Option(
        False, "--overwrite", help="Replace the file if it already exists."
    ),
    part_id: str | None = typer.Option(
        None,
        "--part",
        help=(
            "Table id. A v3_document_part id (docpart_…) comes from entry inspect. "
            "A v2_structured_table id (strtbl_…) comes from results tables "
            "and needs --entry with --kind results-table."
        ),
    ),
    entry: str | None = typer.Option(
        None,
        "--entry",
        help=(
            "Entry ID (etr_…), display ID, or URL. Assay-results filter. "
            "Also required with a strtbl_ id from results tables."
        ),
    ),
    schema_id: str | None = typer.Option(
        None, "--schema", help="Result schema ID (assaysch_…). Assay results only."
    ),
    entries: list[str] | None = typer.Option(
        None,
        "--entries",
        help=(
            "Entry ID (etr_…), display ID, or URL; repeat for several. With "
            "--kind results-table, exports every results table of these entries into one file."
        ),
    ),
    folder: str | None = typer.Option(
        None,
        "--folder",
        help=(
            "Folder ID (lib_…). Exports the results tables of every entry in the folder. "
            "May be narrowed with --modified-after and --modified-before."
        ),
    ),
    project: str | None = typer.Option(
        None,
        "--project",
        help=(
            "Project ID (src_…). Needs --modified-after, --modified-before, or both. "
            "Exports the results tables of the project's entries modified in that range."
        ),
    ),
    modified_after: str | None = typer.Option(
        None,
        "--modified-after",
        help=(
            "Inclusive lower bound on entry modified time, as for entry list. "
            "A bare YYYY-MM-DD is the start of that UTC day."
        ),
    ),
    modified_before: str | None = typer.Option(
        None,
        "--modified-before",
        help=(
            "Inclusive upper bound on entry modified time, as for entry list. "
            "A bare YYYY-MM-DD is the end of that UTC day."
        ),
    ),
) -> Any:
    """Write a table, results table, or assay results to a local file and return a summary.

    Pages are read internally. The response is the row count, columns, path,
    and SHA-256 checksum, not the rows. Link and entity values are written as
    ids. An unset assay field is empty. An existing file is kept unless
    --overwrite is set. Benchling is only read.

    Several entries: with --kind results-table, pick entries with --entries
    (repeatable), --folder, or --project plus --modified-after and/or
    --modified-before. Every results table of those entries goes into one file,
    and each row starts with entry_id, table_name, and table_id. Tables with
    different columns share one column list; a column a table lacks is empty.
    The summary adds entry_count and table_count, and source lists the entries
    and tables. Do not combine these with --part, --entry, or --schema.
    """
    if multi_entry_requested(entries, folder, project, modified_after, modified_before):
        return await export_entries(
            call.runtime.service,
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
        call.runtime.service,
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


@audit_app.command("list")
@command(read_only=True, mcp_params={"limit": mcp_integer(_LIMIT_HELP)})
async def audit_list(
    call: Call,
    object: list[str] | None = typer.Option(None, "--object", help=_AUDIT_OBJECT_HELP),
    action: list[str] | None = typer.Option(
        None, "--action", help="Action display name, such as Created; repeatable, up to 100."
    ),
    user: list[str] | None = typer.Option(
        None, "--user", help="Actor user ID (ent_…); repeatable, up to 100."
    ),
    reason_code: list[str] | None = typer.Option(
        None, "--reason-code", help="Reason code; repeatable, up to 100."
    ),
    created_after: str | None = typer.Option(None, "--created-after", help=_AUDIT_AFTER_HELP),
    created_before: str | None = typer.Option(None, "--created-before", help=_AUDIT_BEFORE_HELP),
    sort: str = typer.Option(
        "created-asc",
        "--sort",
        help="Order: created-asc (oldest first, the default) or created-desc (newest first).",
    ),
    limit: int = typer.Option(50, "--limit", min=1, max=100, help=_LIMIT_HELP),
    cursor: str | None = typer.Option(None, "--cursor", help=_CURSOR_HELP),
) -> Any:
    """List one page of audit-log records, filtered by object, action, user, reason, or time.

    Reads V3 GET /audit-log/items ([List AuditLog items](https://docs.benchling.com/docs/api/benchling-api/audit-log/list)).
    Each record says who changed what, when, and through which client: action,
    event description, old and new value, user, client name, item, and time.
    summary counts the users, clients, actions, and item types on this page and
    gives its first and last event time. Pass next_token back with --cursor.
    With no --object, Benchling returns the records the app may read across the
    tenant. These endpoints are beta and may need audit-log or admin access; a
    403 is reported as access_denied with that note. Reads only.
    """
    return await audit.list_audit_log(
        call.runtime.service,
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


@audit_app.command("get")
@command(read_only=True)
async def audit_get(
    call: Call,
    audit_log_id: str = typer.Argument(..., help="Audit-log ID, as audit list returns it."),
) -> Any:
    """Get one audit-log record by its audit-log ID.

    Reads V3 GET /audit-log/{audit_log_id} ([Get AuditLog by ID](https://docs.benchling.com/docs/api/benchling-api/audit-log/get)).
    The record uses the same keys as audit list. Reads only.
    """
    return await audit.get_audit_log(call.runtime.service, audit_log_id)


@audit_app.command("export")
@command(
    read_only=False,
    mcp_params={
        "max_events": mcp_integer(
            "Most records to write. If more match, nothing is written and an error is returned."
        )
    },
)
async def audit_export(
    call: Call,
    object: str = typer.Option(
        ...,
        "--object",
        help=(
            "One object: an API id such as an entry (etr_…) or result (result_…), "
            "or an entry display ID or entry URL."
        ),
    ),
    output: str = typer.Option(
        ...,
        "--output",
        "-o",
        help="Local file path to write. An existing file is kept unless --overwrite is set.",
    ),
    format: str = typer.Option("csv", "--format", help="File format: csv or json."),
    overwrite: bool = typer.Option(
        False, "--overwrite", help="Replace the file if it already exists."
    ),
    action: list[str] | None = typer.Option(
        None, "--action", help="Action display name, such as Created; repeatable, up to 100."
    ),
    user: list[str] | None = typer.Option(
        None, "--user", help="Actor user ID (ent_…); repeatable, up to 100."
    ),
    reason_code: list[str] | None = typer.Option(
        None, "--reason-code", help="Reason code; repeatable, up to 100."
    ),
    created_after: str | None = typer.Option(None, "--created-after", help=_AUDIT_AFTER_HELP),
    created_before: str | None = typer.Option(None, "--created-before", help=_AUDIT_BEFORE_HELP),
    sort: str = typer.Option(
        "created-asc",
        "--sort",
        help="Order: created-asc (oldest first, the default) or created-desc (newest first).",
    ),
    max_events: int = typer.Option(
        audit.DEFAULT_MAX_EVENTS,
        "--max-events",
        min=1,
        max=audit.MAX_EVENTS_LIMIT,
        help="Most records to write. If more match, nothing is written and an error is returned.",
    ),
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
    kept unless --overwrite is set. Benchling is only read.
    """
    return await audit.export_history(
        call.runtime.service,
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


def _read_json(path: str, what: str) -> Any:
    """Parse a JSON file, or stdin for '-'. Errors name the path, never the content."""
    try:
        raw = sys.stdin.read() if path == "-" else Path(path).read_text("utf-8")
        return json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(
            f"Could not read {what}",
            details={"path": path, "reason": redact_text(str(exc))},
        ) from exc


def _read_spec(path: str) -> dict[str, Any]:
    parsed = _read_json(path, "change spec")
    if not isinstance(parsed, dict):
        raise ValidationError("Change spec must be a JSON object")
    return parsed


def _parse_column_maps(column_map: list[str]) -> dict[str, str]:
    """Turn repeated ``CSV_COLUMN=FIELD`` options into the planner's column map."""
    mapped: dict[str, str] = {}
    for item in column_map:
        column, separator, field = item.partition("=")
        if not separator or not column.strip() or not field.strip():
            raise ValidationError(
                "Each --map must be CSV_COLUMN=FIELD",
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


def _parse_spec_json(text: str) -> dict[str, Any]:
    """Parse an inline --spec-json change spec."""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError(
            "Could not parse --spec-json", details={"reason": redact_text(str(exc))}
        ) from exc
    if not isinstance(parsed, dict):
        raise ValidationError("Change spec must be a JSON object")
    return parsed


def _plan_request(
    family: PlanFamily,
    spec: str | dict[str, Any] | None,
    csv_path: str | None,
    id_column: str | None,
    column_map: list[str],
    spec_json: str | None = None,
) -> dict[str, Any]:
    """Choose the spec (a file path, inline JSON, or an MCP object) or the CSV flags."""
    if sum(value is not None for value in (spec, spec_json, csv_path)) > 1:
        raise ValidationError("Pass only one of --spec, --spec-json, or --csv")
    if spec_json is not None:
        spec = _parse_spec_json(spec_json)
    if csv_path is not None:
        if family != PlanFamily.RESULTS:
            raise ValidationError("CSV result updates require the results family")
        return {
            "operation": "update",
            "csv_path": csv_path,
            "id_column": id_column,
            "column_map": _parse_column_maps(column_map),
        }
    if column_map or id_column is not None:
        raise ValidationError("--id-column and --map require --csv")
    if spec is None:
        raise ValidationError(
            "A change plan needs --spec or --spec-json, or --csv with --id-column and --map"
        )
    return spec if isinstance(spec, dict) else _read_spec(spec)


def _mcp_specification(value: Any) -> dict[str, Any] | None:
    """Check an inline MCP change specification before anything remote is read."""
    return None if value is None else parse_change_specification(value)


_SPECIFICATION = McpParam(
    annotation=Annotated[Any, WithJsonSchema(CHANGE_SPECIFICATION_SCHEMA)],
    description=(
        "Typed change for family, as a JSON object. Document and table changes set "
        "operation. Field changes set schema_fields. Result uploads set table_id (a "
        "results table that already exists in the entry; see results_tables) and "
        "assay_results; result field keys may be system names, field-definition IDs, "
        "or schema display names (translated to system names). An attachment field "
        'value may be {"file": PATH} to upload a '
        "local file as a blob at apply. Result updates set operation to update and pass "
        "csv_path, id_column, and column_map. Omit it only when csv_path is set."
    ),
    convert=_mcp_specification,
)


_RESULTS_SPECIFICATION = McpParam(
    annotation=Annotated[Any, WithJsonSchema(CHANGE_SPECIFICATION_SCHEMA)],
    description=(
        "Result upload spec as a JSON object, the same one changes plan takes for the "
        "results family: table_id and assay_results, or batches of them. Only the "
        "number of records per table is used; nothing is saved."
    ),
    convert=_mcp_specification,
)


@results_app.command("capacity")
@command(read_only=True, cli_only=("spec_json",), mcp_params={"spec": _RESULTS_SPECIFICATION})
async def results_capacity(
    call: Call,
    reference: str = typer.Argument(..., help=_ENTRY_REF_HELP),
    plan_id: str | None = typer.Option(
        None,
        "--plan",
        help="Result upload plan ID in this home, or a portable plan JSON file.",
    ),
    spec: str | None = typer.Option(
        None, "--spec", help="Result upload spec JSON file path, or '-' for stdin."
    ),
    spec_json: str | None = typer.Option(
        None, "--spec-json", help="The result upload spec as inline JSON text."
    ),
    include_schema_pending: bool = typer.Option(
        False,
        "--include-schema-pending",
        help=(
            "Also count pending results of each table's schema on any entry since "
            "--created-after. Reported only; not used for fits."
        ),
    ),
    created_after: str | None = typer.Option(
        None,
        "--created-after",
        help="RFC 3339 time, e.g. 2026-11-19T00:00:00Z. Used with --include-schema-pending.",
    ),
) -> Any:
    """Report how many rows each results table on an entry can still take.

    It is the same check changes plan --family results runs before staging
    anything, run on its own. Benchling limits a results table to 1,000 rows
    ("Result tables cannot have more than 1000 rows", Benchling Help, Capture
    data with Results). Pass --plan, or a result upload spec with --spec or
    --spec-json, to count planned rows; with neither it reports current usage.
    Nothing is saved.

    MCP: spec is the result upload spec as a JSON object.

    Each table has table_id, part_id, name, schema_id, row_count (V3 rowCount),
    submission_status, placeholder_rows, used_rows, pending_known, planned, limit,
    remaining_without_pending, remaining_with_pending, and fits. A table whose
    only row is an empty unsubmitted placeholder uses 0 rows. pending_known
    counts still-pending records from this home's applied upload plans for the
    entry. Benchling does not document whether pending results count toward the
    limit, so fits is unknown_pending when the rows fit only if they do not
    count; fits is unknown when no single V3 part matches the table. An already
    applied --plan adds no planned rows. It exits 0 even when a table does not
    fit; relay next_step. Reads only.
    """
    request = (
        None
        if spec is None and spec_json is None
        else _plan_request(PlanFamily.RESULTS, spec, None, None, [], spec_json)
    )
    return await call.runtime.planner.results_capacity(
        reference,
        plan_id=plan_id,
        spec=request,
        include_schema_pending=include_schema_pending,
        created_after=created_after,
    )


@changes_app.command("plan")
@command(read_only=False, cli_only=("spec_json",), mcp_params={"spec": _SPECIFICATION})
async def changes_plan(
    call: Call,
    entry: str | None = typer.Option(
        None,
        "--entry",
        help="Entry ID (etr_…), display ID, or URL. Omit for entry or container plans.",
    ),
    family: PlanFamily = typer.Option(
        ...,
        case_sensitive=False,
        help="Change family: entry, document, table, fields, results, or containers.",
    ),
    spec: str | None = typer.Option(None, "--spec", help="JSON file path, or '-' for stdin."),
    spec_json: str | None = typer.Option(
        None,
        "--spec-json",
        help="The change spec as inline JSON text, instead of --spec or --csv.",
    ),
    csv_path: str | None = typer.Option(
        None,
        "--csv",
        help="CSV file of result updates. Use with --id-column and --map instead of --spec.",
    ),
    id_column: str | None = typer.Option(
        None,
        "--id-column",
        help="CSV column that holds the V3 result id (result_…). Required with --csv.",
    ),
    column_map: list[str] = typer.Option(
        [],
        "--map",
        help="CSV column mapped to a field, as CSV_COLUMN=FIELD. Repeat for each field.",
    ),
) -> Any:
    """Create an immutable local preview of a change; nothing is written until it is applied.

    CLI: Pass the spec as a file with --spec, or inline with --spec-json.

    MCP: spec is the change spec as a JSON object.

    The spec is a typed change, checked before any remote read; an
    invalid one is a validation_error and nothing is written. Result updates can
    instead read a CSV file: --id-column names the result id, and each --map
    names a field by display name, system name, or field-definition id.

    Results need a table first. The results table must exist in the entry
    before results can be written to it. Check with results tables, create a
    missing table with a document plan that inserts a results_table part (a
    separate write that needs its own approval), then plan the results. A
    results plan whose records name a result schema with no results table on
    the entry fails with results_table_missing; relay its next_step, which
    holds the exact document plan command.

    Inline result uploads pass table_id and assay_results, or batches containing
    table_id and assay_results for each table. This toolkit takes up to 500
    records per table in one plan (Benchling documents 4,000 results per
    bulk-create request). The plan is refused with reason table_capacity_exceeded,
    before any file is staged, when existing plus planned rows would pass a
    table's 1,000-row limit; see results capacity. Result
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
    Entry plans omit --entry and pass entry_template_id, folder_id, and name;
    optional schema_fields are checked against the template schema. Other entry
    families require --entry.
    """
    if family == PlanFamily.ENTRY and entry is not None:
        raise ValidationError("Entry creation plans must not specify --entry")
    if family not in (PlanFamily.ENTRY, PlanFamily.CONTAINERS) and entry is None:
        raise ValidationError("This change family requires --entry")
    request = _plan_request(family, spec, csv_path, id_column, column_map, spec_json)
    return await call.runtime.planner.plan(entry, family, request)


@changes_app.command("apply")
@command(read_only=False, destructive=True)
async def changes_apply(
    call: Call,
    plan_id: str = typer.Argument(..., help="ID of a plan created in this environment."),
    confirm_env: str | None = typer.Option(
        None,
        "--confirm-env",
        help=(
            "Repeat the --env name. Required to apply to a protected environment; "
            "set it only after the person has confirmed that environment name."
        ),
    ),
) -> Any:
    """Apply a previously previewed plan, re-checking its preconditions first.

    CLI: A protected environment is refused unless --env names it on the command
    line and --confirm-env repeats the same name.

    MCP: Writes need env in the server's --allow-writes list; a protected env
    that is not listed is refused with a message saying so, and only a restart
    can enable it. A protected env also needs confirm_env equal to env. Set
    confirm_env only after the person has confirmed that environment name for
    this plan; never guess it or copy it from env.

    Entry creation returns the new entry ID and web_url (its Benchling web-app
    link, or null). A results upload also returns the entry's web_url; relay
    next_step, which links the entry, to have the person accept the pending
    results in the named table. Planned local files are uploaded as blobs first,
    once each with no retry; their blob IDs are in the journal.
    """
    call.authorize_apply(confirm_env)
    return await call.runtime.planner.apply(plan_id)


@changes_app.command("export")
@command(read_only=False)
async def changes_export(
    call: Call,
    plan_id: str = typer.Argument(..., help="ID of a plan in this environment."),
    output: str = typer.Option(..., "--output", help="Path for the self-contained JSON bundle."),
    force: bool = typer.Option(False, "--force", help="Replace the output file if it exists."),
) -> Any:
    """Export a plan and its journal as one portable JSON bundle.

    The bundle includes the plan checksum and journal, but no credentials or
    state-directory path. An existing output file is kept unless --force is set.
    """
    return call.runtime.repository.export_plan_bundle(plan_id, output, force=force)


@changes_app.command("status")
@command(read_only=True)
async def changes_status(
    call: Call,
    plan_id: str | None = typer.Argument(
        None,
        help="Plan ID in this home, or a portable plan JSON file or bundle. Omit with --task.",
    ),
    task_id: str | None = typer.Option(
        None,
        "--task",
        help=(
            "Benchling task ID to read instead of a plan, for example one returned by "
            "POST /assay-results:bulk-create. Omit with a plan ID."
        ),
    ),
    wait: bool = typer.Option(
        False, "--wait", help="Poll result tasks, or the --task task, until completion or timeout."
    ),
    timeout: float = typer.Option(
        300.0, "--timeout", min=0.1, max=3600, help="Maximum wait, in seconds (0.1-3600)."
    ),
) -> Any:
    """Show plan journal and task status; optionally wait for result tasks.

    Pass exactly one of a plan ID or --task. A plan ID accepts a local plan ID
    or portable plan file/bundle. For a plain plan file with no sibling journal,
    use `changes export` in the source home.

    --task reads any Benchling background task with V2 GET /tasks/{task_id},
    such as one a script started with bulk-create, with the same poller and
    backoff as a plan. It returns task_status, result_state, timed_out, and
    remote_task in full; for a failed task, Benchling's message and errors. For
    assay results it lists the created V2 result IDs in record_ids and
    record_count; another kind of task has response_kind other and its
    response_keys listed but not interpreted. Relay next_step. Reads only.
    """
    if plan_id is not None and task_id is None:
        return await call.runtime.planner.status(plan_id, wait=wait, timeout=timeout)
    if task_id is not None and plan_id is None:
        return await call.runtime.planner.task_status(task_id, wait=wait, timeout=timeout)
    raise ValidationError("Pass exactly one of a plan ID or --task")


def _skill_path() -> Path:
    try:
        return find_skill_md()
    except BenchlingAgentError as exc:
        _emit(Envelope.failure(exc))
        raise typer.Exit(int(exc.exit_code)) from None


@skill_app.command("path")
@cli_only("The MCP server publishes SKILL.md as the skill://benchling-tools/SKILL.md resource.")
def skill_path() -> None:
    """Print the absolute path of the installed SKILL.md as plain text.

    Looks in share/benchling-tools under the install prefixes, then in the source
    checkout. A missing file prints a not_found envelope. Read-only and offline.
    """
    typer.echo(str(_skill_path()))


@skill_app.command("show")
@cli_only("The MCP server publishes SKILL.md as the skill://benchling-tools/SKILL.md resource.")
def skill_show() -> None:
    """Print the contents of the installed SKILL.md as Markdown. Read-only and offline."""
    typer.echo(_skill_path().read_text(encoding="utf-8"), nl=False)


def _write_stderr_envelope(envelope: Envelope[Any]) -> None:
    """Startup failures belong on stderr. Stdout is the MCP stdio protocol."""
    sys.stderr.write(_json(envelope) + "\n")
    sys.stderr.flush()


@mcp_app.command("serve")
@cli_only("Starts the MCP server itself.")
def mcp_serve(
    allow_writes: list[str] = typer.Option(
        [],
        "--allow-writes",
        metavar="ENV",
        help="Allow changes_apply in this environment; repeatable.",
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        help="Log MCP requests to stderr. Quiet by default so stdio clients stay readable.",
    ),
) -> None:
    """Run the MCP server on stdio; every tool call selects its environment."""
    from .mcp_server import run_mcp_server
    from .redact import redact_text

    try:
        run_mcp_server(writable_envs=set(allow_writes), verbose=verbose)
    except BenchlingAgentError as exc:
        _write_stderr_envelope(Envelope.failure(exc))
        raise typer.Exit(int(exc.exit_code)) from None
    except Exception as exc:
        error = UpstreamError(
            "MCP server failed to start",
            details={"type": type(exc).__name__, "reason": redact_text(str(exc))},
        )
        _write_stderr_envelope(Envelope.failure(error))
        raise typer.Exit(int(error.exit_code)) from None


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":
    main()
