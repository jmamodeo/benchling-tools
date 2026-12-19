"""The installed ``benchling-tools`` command: arguments, and serving MCP without any."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from benchling_tools import __version__
from benchling_tools.mcp_server import main

ROOT = Path(__file__).resolve().parents[1]


def _never_serve() -> None:
    raise AssertionError("the stdio server must not start")


def test_console_script_uses_the_argument_aware_entry_point() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["scripts"]["benchling-tools"] == "benchling_tools.mcp_server:main"


def test_no_arguments_serve_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr("benchling_tools.mcp_server.run_mcp_server", lambda: seen.append("serve"))
    monkeypatch.setattr(sys, "argv", ["benchling-tools"])
    main()
    assert seen == ["serve"]
    main([])
    assert seen == ["serve", "serve"]


async def test_entry_point_answers_an_mcp_client_without_arguments(tmp_path: Path) -> None:
    server = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from benchling_tools.mcp_server import main\nmain()"],
        env={"BENCHLING_TOOLS_HOME": str(tmp_path)},
    )
    async with (
        asyncio.timeout(60),
        stdio_client(server) as streams,
        ClientSession(*streams) as client,
    ):
        initialized = await client.initialize()
        assert initialized.serverInfo.name == "benchling-tools"
        assert initialized.serverInfo.version == __version__
        names = {tool.name for tool in (await client.list_tools()).tools}
    assert {"auth_status", "doctor"} <= names


def _run(args: list[str], stdin: str = "") -> subprocess.CompletedProcess[str]:
    script = f"import sys\nfrom benchling_tools.mcp_server import main\nmain({args!r})\n"
    env = dict(os.environ)
    return subprocess.run(
        [sys.executable, "-c", script],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_prints_usage_and_exits(flag: str) -> None:
    result = _run([flag])
    assert result.returncode == 0
    assert result.stdout.startswith("usage: benchling-tools")
    assert "--version" in result.stdout
    assert result.stderr == ""


def test_version_prints_the_package_version_and_exits() -> None:
    result = _run(["--version"])
    assert result.returncode == 0
    assert result.stdout == f"benchling-tools {__version__}\n"
    assert result.stderr == ""


@pytest.mark.parametrize("args", [["mcp", "serve"], ["--bogus"], ["serve"]])
def test_other_arguments_are_a_usage_error_on_stderr(args: list[str]) -> None:
    result = _run(args)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("usage: benchling-tools")
    assert "benchling-tools: error:" in result.stderr


def test_help_and_version_do_not_start_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchling_tools.mcp_server.run_mcp_server", _never_serve)
    for args in (["--help"], ["--version"], ["mcp", "serve"]):
        with pytest.raises(SystemExit):
            main(args)
