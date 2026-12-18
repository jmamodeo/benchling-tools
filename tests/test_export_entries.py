"""Export the results tables of several entries into one file, against the fake API."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import runtime_for
from fake_benchling import ENTRY_ID, text_cell
from mcp.shared.memory import create_connected_server_and_client_session as Client
from typer.testing import CliRunner

from benchling_tools import cli
from benchling_tools.errors import NotFoundError, UpstreamError, ValidationError
from benchling_tools.export import export_entries
from benchling_tools.mcp_server import build_mcp_server

SECOND = "etr_list4"
THIRD = "etr_list3"


def _note(table_id: str, name: str, schema_id: str = "assaysch_abc123") -> dict[str, Any]:
    return {
        "type": "results_table",
        "apiId": table_id,
        "name": name,
        "assayResultSchemaId": schema_id,
        "columns": [],
    }


def _install(fake) -> None:
    """Three entries: the main one with one table, a second with two, a third with none."""
    fake.add_results_table("docpart_rt1")
    fake.parts.append(
        {
            "id": "docpart_rt1",
            "__typename": "DocumentPartResultsTable",
            "name": "Assay results",
            "resultSchema": {"__typename": "ResultSchemaRef", "id": "assaysch_abc123"},
        }
    )
    fake.entry_result_tables[ENTRY_ID] = [_note("strtbl_example", "Assay results")]
    fake.add_entry(SECOND, "EXP-4", "Late note")
    fake.add_rows_table(
        "docpart_a",
        "Plate A",
        [{"name": "Ct"}, {"name": "Well"}],
        [[text_cell("21"), text_cell("A1")], [text_cell("22"), text_cell("A2")]],
        entry_id=SECOND,
    )
    fake.add_rows_table(
        "docpart_b",
        "Plate B",
        [{"name": "Well"}, {"name": "entry_id"}],
        [[text_cell("B1"), text_cell("x")]],
        entry_id=SECOND,
    )
    parts = fake.other_entries[SECOND]["parts"]
    parts[0]["apiId"] = "strtbl_a"
    parts[1]["apiId"] = "strtbl_b"
    fake.entry_result_tables[SECOND] = [
        _note("strtbl_a", "Plate A"),
        _note("strtbl_b", "Plate B"),
    ]
    fake.add_entry(THIRD, "EXP-3", "Third note")
    fake.entry_result_tables[THIRD] = []


async def _run(runtime, path: Path, **kwargs: Any) -> dict[str, Any]:
    options: dict[str, Any] = {"kind": "results-table", "file_format": "json"}
    options.update(kwargs)
    return await export_entries(runtime.service, path=str(path), **options)


def _rows(path: Path) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))["rows"]


async def test_list_of_entries_writes_one_file_with_entry_and_table_columns(
    runtime, fake, tmp_path
) -> None:
    _install(fake)
    path = tmp_path / "many.json"
    summary = await _run(runtime, path, entries=[ENTRY_ID, "EXP-4", ENTRY_ID, THIRD])
    assert summary["kind"] == "results-tables"
    assert summary["entry_count"] == 3
    assert summary["table_count"] == 3
    assert summary["row_count"] == 6
    assert summary["columns"] == [
        "entry_id",
        "table_name",
        "table_id",
        "Ct",
        "Well",
        "entry_id__table",
    ]
    assert summary["checksum"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert summary["source"]["selection"] == "entries"
    assert summary["source"]["entry_ids"] == [ENTRY_ID, SECOND, THIRD]
    assert [table["table_id"] for table in summary["source"]["tables"]] == [
        "strtbl_example",
        "strtbl_a",
        "strtbl_b",
    ]
    rows = _rows(path)
    assert rows[0]["entry_id"] == ENTRY_ID
    assert rows[0]["table_name"] == "Assay results"
    assert rows[0]["table_id"] == "strtbl_example"
    assert rows[0]["Ct"] == 12
    assert rows[0]["Well"] is None
    assert rows[3] == {
        "entry_id": SECOND,
        "table_name": "Plate A",
        "table_id": "strtbl_a",
        "Ct": "21",
        "Well": "A1",
        "entry_id__table": None,
    }
    assert rows[5]["table_name"] == "Plate B"
    assert rows[5]["entry_id__table"] == "x"
    assert rows[5]["entry_id"] == SECOND
    assert "rows" not in summary
    assert fake.writes() == []

    csv_path = tmp_path / "many.csv"
    csv_summary = await _run(runtime, csv_path, file_format="csv", entries=[ENTRY_ID, SECOND])
    lines = list(csv.reader(csv_path.read_text(encoding="utf-8").splitlines()))
    assert lines[0] == csv_summary["columns"]
    assert lines[4] == [SECOND, "Plate A", "strtbl_a", "21", "A1", ""]
    assert csv_summary["row_count"] == 6


async def test_folder_selection_follows_every_entry_page(runtime, fake, tmp_path) -> None:
    _install(fake)
    fake.entry_page_size = 1
    path = tmp_path / "folder.json"
    summary = await _run(runtime, path, folder="lib_abc123")
    assert summary["source"]["selection"] == "folder"
    assert summary["source"]["folder_id"] == "lib_abc123"
    assert summary["source"]["entry_ids"] == [ENTRY_ID, SECOND]
    pages = [call for call in fake.calls if call.path.endswith("/entries")]
    assert len(pages) == 2
    assert all(call.params["folderId"] == "lib_abc123" for call in pages)

    narrowed = await _run(
        runtime,
        tmp_path / "folder2.json",
        folder="lib_abc123",
        modified_after="2026-10-01",
    )
    assert narrowed["source"]["entry_ids"] == [SECOND]
    assert narrowed["source"]["modified_after"] == "2026-10-01"


async def test_project_and_date_range_selection(runtime, fake, tmp_path) -> None:
    _install(fake)
    summary = await _run(
        runtime,
        tmp_path / "project.json",
        project="src_abc123",
        modified_after="2026-01-01",
        modified_before="2026-12-31",
    )
    assert summary["source"]["selection"] == "project"
    assert summary["source"]["project_id"] == "src_abc123"
    assert summary["source"]["entry_ids"] == [ENTRY_ID, SECOND]


async def test_selection_with_no_entries_writes_an_empty_export(runtime, fake, tmp_path) -> None:
    _install(fake)
    path = tmp_path / "empty.csv"
    summary = await _run(runtime, path, file_format="csv", folder="lib_none")
    assert summary["row_count"] == 0
    assert summary["entry_count"] == 0
    assert summary["columns"] == ["entry_id", "table_name", "table_id"]
    assert path.read_text(encoding="utf-8") == "entry_id,table_name,table_id\n"


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"entries": [ENTRY_ID], "folder": "lib_abc123"},
        {"folder": "lib_abc123", "project": "src_abc123"},
        {"project": "src_abc123"},
        {"entries": [ENTRY_ID], "modified_after": "2026-01-01"},
        {"entries": [ENTRY_ID], "part_id": "docpart_rt1"},
        {"entries": [ENTRY_ID], "entry": ENTRY_ID},
        {"entries": [ENTRY_ID], "schema_id": "assaysch_abc123"},
        {"entries": [ENTRY_ID], "kind": "table"},
        {"entries": "etr_x"},
        {"entries": [""]},
        {"entries": [ENTRY_ID], "file_format": "xml"},
        {"folder": "lib_abc123", "modified_after": "yesterday"},
        {
            "folder": "lib_abc123",
            "modified_after": "2026-02-01",
            "modified_before": "2026-01-01",
        },
        {"modified_after": "2026-01-01"},
    ],
)
async def test_bad_selection_is_rejected_before_any_request(
    runtime, fake, tmp_path, kwargs
) -> None:
    with pytest.raises(ValidationError):
        await _run(runtime, tmp_path / "bad.json", **kwargs)
    assert fake.calls == []
    assert not (tmp_path / "bad.json").exists()


async def test_unknown_entry_fails_and_writes_nothing(runtime, fake, tmp_path) -> None:
    _install(fake)
    with pytest.raises(NotFoundError):
        await _run(runtime, tmp_path / "missing.json", entries=[ENTRY_ID, "EXP-404"])
    assert not (tmp_path / "missing.json").exists()


async def test_existing_file_is_kept_unless_overwrite(runtime, fake, tmp_path) -> None:
    _install(fake)
    path = tmp_path / "keep.json"
    path.write_text("keep", encoding="utf-8")
    with pytest.raises(ValidationError):
        await _run(runtime, path, entries=[ENTRY_ID])
    assert path.read_text(encoding="utf-8") == "keep"
    summary = await _run(runtime, path, entries=[ENTRY_ID], overwrite=True)
    assert summary["row_count"] == 3


@pytest.fixture
def invoke(benchling_env, fake, monkeypatch):
    monkeypatch.setattr(cli, "Runtime", lambda environment: runtime_for(fake, environment))

    def run(*args: str):
        result = CliRunner().invoke(cli.app, [*args, "--env", "sandbox"])
        payload = json.loads(result.stdout) if result.stdout.strip() else {}
        return result.exit_code, payload

    return run


def test_cli_export_entries_and_plain_export_are_unchanged(invoke, fake, tmp_path) -> None:
    _install(fake)
    path = tmp_path / "cli.json"
    code, payload = invoke(
        "export",
        "--kind",
        "results-table",
        "--entries",
        ENTRY_ID,
        "--entries",
        SECOND,
        "--format",
        "json",
        "--output",
        str(path),
    )
    assert code == 0, payload
    assert payload["data"]["kind"] == "results-tables"
    assert payload["data"]["entry_count"] == 2

    single = tmp_path / "single.csv"
    code, payload = invoke(
        "export",
        "--kind",
        "results-table",
        "--part",
        "docpart_rt1",
        "--format",
        "csv",
        "--output",
        str(single),
    )
    assert code == 0
    assert payload["data"]["kind"] == "results-table"
    assert "entry_count" not in payload["data"]
    assert single.read_text(encoding="utf-8").splitlines()[0] == "Ct"

    code, payload = invoke(
        "export",
        "--kind",
        "results-table",
        "--project",
        "src_abc123",
        "--format",
        "json",
        "--output",
        str(tmp_path / "nodate.json"),
    )
    assert code != 0
    assert payload["error"]["code"] == "validation_error"


async def test_mcp_export_accepts_entries(pool, fake, tmp_path) -> None:
    _install(fake)
    path = tmp_path / "mcp.json"
    async with Client(build_mcp_server(pool)._mcp_server) as client:
        tools = await client.list_tools()
        export = next(tool for tool in tools.tools if tool.name == "export")
        assert export.annotations is not None
        assert export.annotations.readOnlyHint is False
        for name in ("entries", "folder", "project", "modified_after", "modified_before"):
            assert name in export.inputSchema["properties"]
        result = await client.call_tool(
            "export",
            {
                "env": "sandbox",
                "kind": "results-table",
                "output": str(path),
                "format": "json",
                "entries": [ENTRY_ID, SECOND],
            },
        )
    assert result.isError is False
    data = result.structuredContent["data"]
    assert data["kind"] == "results-tables"
    assert data["table_count"] == 3
    assert fake.writes() == []


async def test_table_without_a_name_and_assay_fallback_are_reported(
    runtime, fake, tmp_path
) -> None:
    _install(fake)
    # No V3 part matches strtbl_b, so it is read as assay results for its schema.
    parts = fake.other_entries[SECOND]["parts"]
    fake.other_entries[SECOND]["parts"] = [part for part in parts if part["id"] != "docpart_b"]
    fake.add_rows_table("docpart_c", "Plate C", [{"name": "Ct"}], [], entry_id=SECOND)
    fake.other_entries[SECOND]["parts"][-1]["apiId"] = "strtbl_c"
    fake.entry_result_tables[SECOND].append(_note("strtbl_c", ""))
    fake.entry_result_tables[SECOND][1]["name"] = None
    summary = await _run(runtime, tmp_path / "fallback.json", entries=[SECOND])
    tables = summary["source"]["tables"]
    assert tables[1]["export_via"] == "assay_results"
    assert tables[1]["table_name"] is None
    assert tables[2]["table_id"] == "strtbl_c"
    assert tables[2]["table_name"] == "Plate C"


async def test_repeated_entry_page_token_stops_the_export(runtime, fake, tmp_path) -> None:
    _install(fake)
    fake.repeat_next_token = True
    fake.entry_page_size = 1
    with pytest.raises(UpstreamError):
        await _run(runtime, tmp_path / "loop.json", folder="lib_abc123")
    assert not (tmp_path / "loop.json").exists()


async def test_renamed_identity_column_does_not_merge_with_a_real_suffix_column(
    runtime, fake, tmp_path
) -> None:
    _install(fake)
    # SECOND's Plate B has a column named entry_id, which is renamed.
    ninth = "etr_list9"
    fake.add_entry(ninth, "EXP-9", "Ninth note")
    fake.add_rows_table(
        "docpart_d",
        "Plate D",
        [{"name": "entry_id__table"}, {"name": "Well"}],
        [[text_cell("own value"), text_cell("D1")]],
        entry_id=ninth,
    )
    fake.other_entries[ninth]["parts"][-1]["apiId"] = "strtbl_d"
    fake.entry_result_tables[ninth] = [_note("strtbl_d", "Plate D")]
    path = tmp_path / "collide.json"
    summary = await _run(runtime, path, entries=[SECOND, ninth])
    assert "entry_id__table_" in summary["columns"]
    assert "entry_id__table" in summary["columns"]
    rows = {row["table_id"]: row for row in _rows(path)}
    assert rows["strtbl_b"]["entry_id__table_"] == "x"
    assert rows["strtbl_b"]["entry_id__table"] is None
    assert rows["strtbl_d"]["entry_id__table"] == "own value"
    assert rows["strtbl_d"]["entry_id__table_"] is None
    assert rows["strtbl_b"]["entry_id"] == SECOND


async def test_duplicate_entries_and_empty_tables_and_nested_values(
    runtime, fake, tmp_path
) -> None:
    _install(fake)
    # Duplicate entry IDs (by ID and display ID) are deduplicated
    empty_entry = "etr_empty1"
    fake.add_entry(empty_entry, "EXP-EMPTY", "No tables")
    fake.entry_result_tables[empty_entry] = []

    zero_rows_entry = "etr_zero1"
    fake.add_entry(zero_rows_entry, "EXP-ZERO", "Zero-row table")
    fake.add_rows_table(
        "docpart_zero",
        "Empty Plate",
        [{"name": "Score"}, {"name": "Tags"}],
        [],
        entry_id=zero_rows_entry,
    )
    fake.other_entries[zero_rows_entry]["parts"][-1]["apiId"] = "strtbl_zero"
    fake.entry_result_tables[zero_rows_entry] = [_note("strtbl_zero", "Empty Plate")]

    nested_entry = "etr_nest1"
    fake.add_entry(nested_entry, "EXP-NEST", "Nested values")
    fake.add_rows_table(
        "docpart_nest",
        "Nested Plate",
        [{"name": "Score"}, {"name": "Tags"}],
        [[{"inputValue": {"value": None}}, {"inputValue": {"value": ["a", "b"]}}]],
        entry_id=nested_entry,
    )
    fake.other_entries[nested_entry]["parts"][-1]["apiId"] = "strtbl_nest"
    fake.entry_result_tables[nested_entry] = [_note("strtbl_nest", "Nested Plate")]

    json_path = tmp_path / "dedup.json"
    summary = await _run(
        runtime,
        json_path,
        entries=[ENTRY_ID, ENTRY_ID, empty_entry, zero_rows_entry, nested_entry],
    )
    assert summary["entry_count"] == 4
    assert summary["source"]["entry_ids"] == [ENTRY_ID, empty_entry, zero_rows_entry, nested_entry]
    rows = _rows(json_path)
    nested_row = [r for r in rows if r["entry_id"] == nested_entry][0]
    assert nested_row["Score"] is None
    assert nested_row["Tags"] == ["a", "b"]

    csv_path = tmp_path / "dedup.csv"
    await _run(
        runtime,
        csv_path,
        file_format="csv",
        entries=[zero_rows_entry, nested_entry],
    )
    csv_rows = list(csv.reader(csv_path.read_text(encoding="utf-8").splitlines()))
    assert csv_rows[0] == ["entry_id", "table_name", "table_id", "Score", "Tags"]
    assert csv_rows[1][:4] == [nested_entry, "Nested Plate", "strtbl_nest", ""]
    assert json.loads(csv_rows[1][4]) == ["a", "b"]


async def test_select_entries_dedups_repeated_ids_and_catches_token_cycles(
    runtime, fake, tmp_path, monkeypatch
) -> None:
    _install(fake)
    pages = iter(
        [
            {"items": [{"id": ENTRY_ID}, {"id": None}], "next_token": "tok_a"},
            {"items": [{"id": ENTRY_ID}, {"id": SECOND}], "next_token": None},
        ]
    )

    async def fake_list_entries(**kwargs):
        return next(pages)

    monkeypatch.setattr(runtime.service, "list_entries", fake_list_entries)
    with pytest.raises(UpstreamError, match="entry without an id"):
        await _run(runtime, tmp_path / "dedup_pages.json", folder="lib_abc123")
    assert not (tmp_path / "dedup_pages.json").exists()

    dedup_pages = iter(
        [
            {"items": [{"id": ENTRY_ID}], "next_token": "tok_a"},
            {"items": [{"id": ENTRY_ID}, {"id": SECOND}], "next_token": None},
        ]
    )

    async def fake_dedup(**kwargs):
        return next(dedup_pages)

    monkeypatch.setattr(runtime.service, "list_entries", fake_dedup)
    summary = await _run(runtime, tmp_path / "dedup_pages.json", folder="lib_abc123")
    assert summary["source"]["entry_ids"] == [ENTRY_ID, SECOND]

    # Alternating token cycle (tok_a -> tok_b -> tok_a) must raise UpstreamError
    cycle_pages = iter(
        [
            {"items": [{"id": ENTRY_ID}], "next_token": "tok_a"},
            {"items": [{"id": SECOND}], "next_token": "tok_b"},
            {"items": [{"id": ENTRY_ID}], "next_token": "tok_a"},
        ]
    )

    async def fake_cycle(**kwargs):
        return next(cycle_pages)

    monkeypatch.setattr(runtime.service, "list_entries", fake_cycle)
    with pytest.raises(UpstreamError, match="repeated pagination token"):
        await _run(runtime, tmp_path / "cycle.json", folder="lib_abc123")
    assert not (tmp_path / "cycle.json").exists()


async def test_export_entries_rejects_bare_string_entries_and_reversed_dates(
    runtime, fake, tmp_path
) -> None:
    _install(fake)
    with pytest.raises(ValidationError):
        await _run(runtime, tmp_path / "str.json", entries=ENTRY_ID)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await _run(
            runtime,
            tmp_path / "reversed.json",
            project="src_proj1",
            modified_after="2026-06-10",
            modified_before="2026-06-01",
        )


async def test_select_entries_forwards_modified_before_limit_and_cursor(
    runtime, fake, tmp_path, monkeypatch
) -> None:
    _install(fake)
    calls: list[dict[str, object]] = []
    pages = iter(
        [
            {"items": [{"id": ENTRY_ID}], "next_token": "tok_page_2"},
            {"items": [{"id": SECOND}], "next_token": None},
        ]
    )

    async def fake_list_entries(**kwargs):
        calls.append(kwargs)
        return next(pages)

    monkeypatch.setattr(runtime.service, "list_entries", fake_list_entries)
    out_path = tmp_path / "before_paged.json"
    summary = await _run(
        runtime,
        out_path,
        project="src_proj1",
        modified_before="2026-06-15",
    )
    assert len(calls) == 2
    assert calls[0]["modified_before"] == "2026-06-15"
    assert calls[0]["cursor"] is None
    assert calls[0]["limit"] == 100
    assert calls[1]["modified_before"] == "2026-06-15"
    assert calls[1]["cursor"] == "tok_page_2"
    assert calls[1]["limit"] == 100
    assert summary["format"] == "json"
    assert summary["path"] == str(out_path)
    assert summary["source"]["project_id"] == "src_proj1"
    assert summary["source"]["modified_before"] == "2026-06-15"
    assert summary["source"]["tables"][0]["entry_id"] == ENTRY_ID
    assert summary["source"]["tables"][0]["row_count"] == 3
    assert summary["source"]["tables"][0]["part_id"] == "docpart_rt1"
    doc = json.loads(out_path.read_text(encoding="utf-8"))
    assert doc["kind"] == "results-tables"
    assert doc["source"]["entry_ids"] == [ENTRY_ID, SECOND]


async def test_multi_column_names_renames_later_identity_column_when_entry_id_absent(
    runtime, fake, tmp_path
) -> None:
    _install(fake)
    tenth = "etr_list10"
    fake.add_entry(tenth, "EXP-10", "Tenth note")
    fake.add_rows_table(
        "docpart_e",
        "Plate E",
        [{"name": "table_id"}, {"name": "After"}],
        [[text_cell("v2"), text_cell("v3")]],
        entry_id=tenth,
    )
    fake.other_entries[tenth]["parts"][-1]["apiId"] = "strtbl_e"
    fake.entry_result_tables[tenth] = [_note("strtbl_e", "Plate E")]

    out_path = tmp_path / "later_identity.json"
    summary = await _run(runtime, out_path, entries=[tenth])
    assert "table_id__table" in summary["columns"]
    assert "After" in summary["columns"]
    rows = _rows(out_path)
    assert rows[0]["table_id"] == "strtbl_e"
    assert rows[0]["table_id__table"] == "v2"
    assert rows[0]["After"] == "v3"


def _answer(runtime, match, change) -> None:
    """Change the decoded 200 reply of requests whose path matches ``match``."""
    original = runtime.service.api.request

    async def wrapped(method, path, **kwargs):
        payload = await original(method, path, **kwargs)
        if match(path) and isinstance(payload, dict):
            changed = change(dict(payload))
            if changed is not None:
                return changed
        return payload

    runtime.service.api.request = wrapped


def _entry_body(payload: dict, change) -> dict:
    if isinstance(payload.get("entry"), dict):
        return {**payload, "entry": change(dict(payload["entry"]))}
    return change(payload)


async def test_malformed_entry_days_or_notes_is_upstream_error_and_writes_nothing(
    runtime, fake, tmp_path
) -> None:
    base_request = runtime.service.api.request
    changes = {
        "days_null": lambda e: {**e, "days": None},
        "days_str": lambda e: {**e, "days": "x"},
        "day_not_object": lambda e: {**e, "days": [*e["days"], "junk"]},
        "notes_null": lambda e: {**e, "days": [{**d, "notes": None} for d in e["days"]]},
        "notes_str": lambda e: {**e, "days": [{**d, "notes": "x"} for d in e["days"]]},
        "note_not_object": lambda e: {
            **e,
            "days": [{**d, "notes": [*d["notes"], "junk"]} for d in e["days"]],
        },
    }
    for name, change in changes.items():
        runtime.service.api.request = base_request
        _install(fake)
        _answer(
            runtime,
            lambda path: path.startswith("/entries/"),
            lambda payload, change=change: _entry_body(payload, change),
        )
        path = tmp_path / f"{name}.json"
        with pytest.raises(UpstreamError, match="unexpected entry structure"):
            await _run(runtime, path, entries=[SECOND])
        assert not path.exists()


async def test_entry_without_days_or_notes_and_empty_days_stay_empty(
    runtime, fake, tmp_path
) -> None:
    base_request = runtime.service.api.request
    for name, change in {
        "no_days": lambda e: {k: v for k, v in e.items() if k != "days"},
        "no_notes": lambda e: {
            **e,
            "days": [{k: v for k, v in d.items() if k != "notes"} for d in e["days"]],
        },
        "empty_days": lambda e: {**e, "days": []},
    }.items():
        runtime.service.api.request = base_request
        _install(fake)
        _answer(
            runtime,
            lambda path: path.startswith("/entries/"),
            lambda payload, change=change: _entry_body(payload, change),
        )
        summary = await _run(runtime, tmp_path / f"{name}.json", entries=[SECOND])
        assert summary["table_count"] == 0


async def test_listed_entry_without_an_id_is_upstream_error(runtime, fake, tmp_path) -> None:
    base_request = runtime.service.api.request
    for key, target, selection in (
        ("entries", "/entries", {"folder": "lib_abc123"}),
        ("items", "/entry/items", {"project": "src_abc123", "modified_after": "2026-01-01"}),
    ):
        runtime.service.api.request = base_request
        _install(fake)

        def drop_id(payload, key=key):
            items = payload[key]
            return {**payload, key: [*items, {k: v for k, v in items[0].items() if k != "id"}]}

        _answer(runtime, lambda path, target=target: path == target, drop_id)
        path = tmp_path / f"noid_{key}.json"
        with pytest.raises(UpstreamError, match="entry without an id"):
            await _run(runtime, path, **selection)
        assert not path.exists()


async def test_non_string_next_token_while_paging_tables_writes_nothing(
    runtime, fake, tmp_path
) -> None:
    base_request = runtime.service.api.request
    for bad in (0, False, 5, ["a"]):
        runtime.service.api.request = base_request
        _install(fake)
        fake.parts_page_size = 1
        _answer(
            runtime,
            lambda path: path.endswith("/parts/items"),
            lambda payload, bad=bad: (
                {**payload, "nextToken": bad} if payload.get("nextToken") else None
            ),
        )
        path = tmp_path / "parts.json"
        with pytest.raises(UpstreamError, match="pagination token that is not a string"):
            await _run(runtime, path, entries=[ENTRY_ID, SECOND])
        assert not path.exists()

        runtime.service.api.request = base_request
        _install(fake)
        fake.parts = [part for part in fake.parts if part["id"] != "docpart_rt1"]
        fake.results_page_size = 1
        _answer(
            runtime,
            lambda path: path == "/result/items",
            lambda payload, bad=bad: (
                {**payload, "nextToken": bad} if payload.get("nextToken") else None
            ),
        )
        path = tmp_path / "assay.json"
        with pytest.raises(UpstreamError, match="pagination token that is not a string"):
            await _run(runtime, path, entries=[ENTRY_ID])
        assert not path.exists()

    # The stricter token check ends with the export, so the service's API is unchanged.
    runtime.service.api.request = base_request
    _install(fake)
    summary = await _run(runtime, tmp_path / "after.json", entries=[ENTRY_ID, SECOND])
    assert summary["row_count"] == 6
    assert runtime.service.api.request == base_request


async def test_strict_token_check_stays_inside_the_several_entry_export(
    runtime, fake, tmp_path
) -> None:
    """A concurrent call on the same client keeps the shared pager's older behavior."""
    _install(fake)
    fake.parts_page_size = 1
    started = asyncio.Event()
    release = asyncio.Event()
    original = runtime.service.api.request

    async def wrapped(method, path, **kwargs):
        payload = await original(method, path, **kwargs)
        if path.endswith("/parts/items") and not started.is_set():
            started.set()
            await release.wait()
        if path.endswith("/parts/items") and isinstance(payload, dict) and payload.get("nextToken"):
            return {**payload, "nextToken": 0}
        return payload

    runtime.service.api.request = wrapped
    export_task = asyncio.create_task(
        _run(runtime, tmp_path / "during.json", entries=[ENTRY_ID, SECOND])
    )
    await started.wait()
    # This task did not start the export, so it must not inherit the stricter check.
    seen = [
        item
        async for item in runtime.service.api.paginate(
            f"/entry/{ENTRY_ID}/parts/items", params={"pageSize": 1}
        )
    ]
    release.set()
    with pytest.raises(UpstreamError, match="pagination token that is not a string"):
        await export_task
    assert seen
    assert not (tmp_path / "during.json").exists()


async def test_table_name_that_is_not_a_string_falls_back_to_the_loaded_name(
    runtime, fake, tmp_path
) -> None:
    _install(fake)
    fake.entry_result_tables[SECOND][1]["name"] = 7
    summary = await _run(runtime, tmp_path / "names.json", entries=[SECOND])
    tables = summary["source"]["tables"]
    assert tables[1]["table_id"] == "strtbl_b"
    assert tables[1]["table_name"] == "Plate B"


async def test_older_results_tables_listing_keeps_reading_null_days_as_empty(runtime, fake) -> None:
    _install(fake)
    before = await runtime.service.list_result_tables(SECOND)
    _answer(
        runtime,
        lambda path: path.startswith("/entries/"),
        lambda payload: _entry_body(payload, lambda e: {**e, "days": None}),
    )
    listed = await runtime.service.list_result_tables(SECOND)
    assert listed["items"] == []
    # The several-entry export still rejects the same reply.
    with pytest.raises(UpstreamError, match="unexpected entry structure"):
        await runtime.service.list_result_tables(SECOND, strict_structure=True)
    assert before["items"]
