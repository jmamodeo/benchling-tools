"""`results_rows` reads table rows only; no doc or tool should claim it takes pending results."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from benchling_tools.row_filter import WHERE_NOTE

ROOT = Path(__file__).resolve().parents[1]
CLAIM = re.compile(r"results_rows[^`.;\n]*include_pending")
POINTERS = (
    "results_list",
    "include_pending",
    "results_pending",
    "results_diff",
    "results_verify",
    "payload",
)


def _text_files() -> list[Path]:
    return [
        ROOT / "README.md",
        ROOT / "SKILL.md",
        ROOT / "CHANGELOG.md",
        *sorted((ROOT / "docs").glob("*.md")),
    ]


@pytest.mark.parametrize("path", _text_files(), ids=lambda path: path.name)
def test_docs_do_not_claim_results_rows_takes_pending(path: Path) -> None:
    assert CLAIM.findall(path.read_text(encoding="utf-8")) == []


async def test_mcp_results_rows_has_no_pending_argument(client) -> None:
    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    rows = tools["results_rows"]
    assert "include_pending" not in rows.inputSchema["properties"]
    assert "pending_created_after" not in rows.inputSchema["properties"]
    for pointer in POINTERS:
        assert pointer in rows.description
        assert pointer in WHERE_NOTE
    assert "inline payload" in WHERE_NOTE
    for tool in tools.values():
        assert CLAIM.findall(tool.description or "") == [], tool.name


def test_claim_pattern_catches_the_overstated_wording() -> None:
    assert CLAIM.search("MCP results_rows takes include_pending")
    assert not CLAIM.search(
        "`results_rows` has no pending option; use `results_diff` with include_pending."
    )
