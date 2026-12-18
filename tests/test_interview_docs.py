"""Keep the setup examples, safety documentation and offline MCP demo consistent."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
SETUP = (ROOT / "docs" / "setup.md").read_text(encoding="utf-8")
DEMO = (ROOT / "docs" / "demo.md").read_text(encoding="utf-8")
ARCHITECTURE = (ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
THREAT = (ROOT / "docs" / "threat-model.md").read_text(encoding="utf-8")
CAST = (ROOT / "docs" / "demo.cast").read_text(encoding="utf-8")

_URL = re.compile(r"https://[^\s)`]+")
_ALLOWED_HOSTS = {
    "your-tenant.benchling.com",
    "your-tenant-dev.benchling.com",
    "www.benchling.com",
    "docs.benchling.com",
    "help.benchling.com",
    "github.com",
    "img.shields.io",
    "modelcontextprotocol.io",
    "keepachangelog.com",
    "semver.org",
    "docs.astral.sh",
    "pypi.org",
}


def _hosts(text: str) -> set[str]:
    hosts: set[str] = set()
    for url in _URL.findall(text):
        host = url.split("//", 1)[1].split("/", 1)[0].strip("`.,;:\"'")
        if host:
            hosts.add(host)
    return hosts


def test_architecture_explains_plan_apply_and_journal() -> None:
    assert "```mermaid" in ARCHITECTURE
    assert "ChangePlanner.plan" in ARCHITECTURE
    assert "ChangePlanner.apply" in ARCHITECTURE
    assert "applying" in ARCHITECTURE
    assert "checksum_for" in ARCHITECTURE
    assert "modifiedAt" in ARCHITECTURE


def test_threat_model_covers_the_four_risks() -> None:
    lowered = THREAT.casefold()
    for phrase in (
        "client secret",
        "stale",
        "replay",
        "write",
        "agent",
        "plaintext",
        "approval",
        "tenant",
        "checksum",
        "idempotency",
    ):
        assert phrase in lowered
    assert "PlanRepository._verify_plan" in THREAT
    assert "BenchlingAPI.request" in THREAT
    assert "plans/result_update.py" in THREAT


def test_client_configs_launch_one_stdio_server_with_placeholders() -> None:
    for text in (README, SETUP):
        block = re.search(r"```json\n(.*?)\n```", text, re.DOTALL)
        assert block
        servers = json.loads(block.group(1))["mcpServers"]
        (server,) = servers.values()
        assert server["command"] == "uvx"
        assert server["args"] == ["benchling-tools"]
        assert server["env"] == {
            "BENCHLING_TENANT_URL": "https://your-tenant.benchling.com",
            "BENCHLING_CLIENT_ID": "your-client-id",
            "BENCHLING_CLIENT_SECRET": "your-client-secret",
        }
        assert "plaintext" in text.casefold()


def test_readme_links_the_offline_mcp_demo() -> None:
    assert "(docs/demo.md)" in README
    assert "(demo.gif)" in DEMO
    assert "(demo.cast)" in DEMO
    assert "scripts/demo.py" in DEMO


def test_cast_is_asciinema_v2_from_the_fixture() -> None:
    header, *events = CAST.splitlines()
    parsed = json.loads(header)
    assert parsed["version"] == 2
    assert parsed["title"] == "benchling-tools fixture demo"
    assert "USER" not in parsed.get("env", {})
    assert events
    payload = "".join(json.loads(line)[2] for line in events)
    transcript = DEMO.split("<!-- demo-transcript:start -->", 1)[1].split(
        "<!-- demo-transcript:end -->", 1
    )[0]
    assert transcript.split("```console\n", 1)[1].split("\n```", 1)[0] in payload
    assert "> entry_inspect" in payload
    assert payload.index("> changes_plan") < payload.index("> changes_apply")
    assert "remote writes so far: 0" in payload
    assert "remote writes in total: 1" in payload
    assert "Entry version changed after the plan was created" in payload
    assert "Plan has already been applied or attempted" in payload
    for forbidden in ("client_secret", "access_token", "fixture-secret", "fixture-token"):
        assert forbidden not in payload
    gif = ROOT / "docs" / "demo.gif"
    assert gif.read_bytes()[:6] == b"GIF89a"


def test_new_docs_use_placeholder_hosts_only() -> None:
    combined = "\n".join([ARCHITECTURE, THREAT, CAST, README, SETUP, DEMO])
    unexpected = _hosts(combined) - _ALLOWED_HOSTS
    assert unexpected == set()
