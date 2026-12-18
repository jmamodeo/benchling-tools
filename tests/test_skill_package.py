"""The packaged SKILL.md: locating it, the MCP resource,
and the built wheel."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session as Client

from benchling_tools import __version__, skill
from benchling_tools.mcp_server import SKILL_RESOURCE_URI, build_mcp_server

ROOT = Path(__file__).resolve().parents[1]
SKILL_BYTES = (ROOT / "SKILL.md").read_bytes()
WHEEL_MEMBER = f"benchling_tools-{__version__}.data/data/share/benchling-tools/SKILL.md"


def test_skill_resource_has_renamed_uri() -> None:
    assert SKILL_RESOURCE_URI == "skill://benchling-tools/SKILL.md"


def test_installed_data_file_is_preferred(tmp_path, monkeypatch) -> None:
    installed = tmp_path / "share" / "benchling-tools" / "SKILL.md"
    installed.parent.mkdir(parents=True)
    installed.write_text("installed\n", encoding="utf-8")
    monkeypatch.setattr(skill, "_data_roots", lambda: [tmp_path])
    assert skill.find_skill_md() == installed
    assert skill.read_skill_md() == "installed\n"


def test_source_checkout_is_the_fallback(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(skill, "_data_roots", lambda: [tmp_path])
    assert skill.find_skill_md() == ROOT / "SKILL.md"


def test_checkout_without_pyproject_is_not_used(tmp_path, monkeypatch) -> None:
    (tmp_path / "SKILL.md").write_text("stray\n", encoding="utf-8")
    monkeypatch.setattr(skill, "_data_roots", lambda: [tmp_path / "prefix"])
    monkeypatch.setattr(skill, "_REPO_ROOT", tmp_path)
    with pytest.raises(skill.NotFoundError) as caught:
        skill.find_skill_md()
    assert str(tmp_path / "SKILL.md") in caught.value.details["searched"]


def test_data_roots_include_prefixes_and_user_scheme() -> None:
    roots = skill._data_roots()
    assert Path(sys.prefix) in roots
    assert Path(sys.base_prefix) in roots
    assert len(roots) == len(set(roots))


def test_data_roots_skip_schemes_without_a_data_path(monkeypatch) -> None:
    monkeypatch.setattr(skill.sysconfig, "get_paths", lambda scheme=None: {})
    assert skill._data_roots() == list(dict.fromkeys([Path(sys.prefix), Path(sys.base_prefix)]))


async def test_mcp_serves_skill_md_as_a_resource() -> None:
    async with Client(build_mcp_server()._mcp_server) as client:
        listed = await client.list_resources()
        assert [str(item.uri) for item in listed.resources] == [SKILL_RESOURCE_URI]
        assert listed.resources[0].mimeType == "text/markdown"
        result = await client.read_resource(SKILL_RESOURCE_URI)
    assert result.contents[0].text.encode("utf-8") == SKILL_BYTES


def _wheel(tmp_path: Path) -> Path:
    """The wheel in BENCHLING_TOOLS_WHEEL_DIR (CI build job), else one built here."""
    configured = os.environ.get("BENCHLING_TOOLS_WHEEL_DIR")
    if configured:
        out = Path(configured)
    else:
        uv = shutil.which("uv")
        if uv is None:
            pytest.skip("uv is needed to build the wheel")
        out = tmp_path / "dist"
        subprocess.run(
            [uv, "build", "--wheel", "--out-dir", str(out), str(ROOT)],
            check=True,
            capture_output=True,
        )
    wheels = sorted(out.glob(f"benchling_tools-{__version__}-*.whl"))
    assert len(wheels) == 1, wheels
    return wheels[0]


@pytest.mark.wheel
async def test_installed_wheel_starts_without_credentials(tmp_path) -> None:
    server = StdioServerParameters(
        command="uvx",
        args=["--from", str(_wheel(tmp_path).resolve()), "benchling-tools"],
        cwd=tmp_path,
        env={"BENCHLING_TOOLS_HOME": str(tmp_path / "state")},
    )
    async with (
        asyncio.timeout(120),
        stdio_client(server) as streams,
        ClientSession(*streams) as client,
    ):
        initialized = await client.initialize()
        assert initialized.serverInfo.name == "benchling-tools"
        names = {tool.name for tool in (await client.list_tools()).tools}
        assert {"auth_status", "doctor", "changes_plan", "changes_apply"} <= names
        missing = ["BENCHLING_TENANT_URL", "BENCHLING_CLIENT_ID", "BENCHLING_CLIENT_SECRET"]
        status = await client.call_tool("auth_status", {})
        assert status.structuredContent["data"] == {"configured": False, "missing": missing}
        doctor = await client.call_tool("doctor", {})
        assert doctor.structuredContent["error"]["details"]["missing"] == missing
        skill_resource = await client.read_resource(SKILL_RESOURCE_URI)
        assert skill_resource.contents[0].text.encode() == SKILL_BYTES


@pytest.mark.wheel
def test_built_wheel_ships_identical_skill_md(tmp_path) -> None:
    with zipfile.ZipFile(_wheel(tmp_path)) as wheel:
        assert WHEEL_MEMBER in wheel.namelist()
        assert wheel.read(WHEEL_MEMBER) == SKILL_BYTES


@pytest.mark.wheel
def test_built_wheel_does_not_advertise_a_typed_python_api(tmp_path) -> None:
    with zipfile.ZipFile(_wheel(tmp_path)) as wheel:
        names = wheel.namelist()
        assert not [name for name in names if name.endswith("py.typed")]
        metadata = next(name for name in names if name.endswith(".dist-info/METADATA"))
        assert "Typing :: Typed" not in wheel.read(metadata).decode()
