"""results find: results of one schema matched by field value, grouped by entry."""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import runtime_for
from fake_benchling import ENTRY_ID
from mcp.shared.memory import create_connected_server_and_client_session as Client
from typer.testing import CliRunner

from benchling_tools import cli
from benchling_tools.errors import NotFoundError, UpstreamError, ValidationError
from benchling_tools.mcp_server import build_mcp_server
from benchling_tools.results_find import find_results

SCHEMA = "assaysch_abc123"
OTHER_ENTRY = "etr_other1"


def field(field_id: str, value: object) -> dict:
    return {
        "__typename": "SchemaFieldValue",
        "fieldDefinition": {"id": field_id, "__typename": "SchemaFieldDefinitionRef"},
        "value": value,
    }


def text(value: str) -> dict:
    return {"__typename": "TextValue", "value": value}


def result(
    result_id: str,
    run: str | None,
    *,
    entry: str | None = ENTRY_ID,
    created: str = "2026-11-19T00:00:00Z",
    schema: str = SCHEMA,
    **extra: object,
) -> dict:
    fields = [field("assayfield_run", text(run))] if run is not None else []
    fields.append(field("assayfield_well", text("A1")))
    return {
        "__typename": "Result",
        "id": result_id,
        "schemaId": schema,
        "entryId": entry,
        "createdAt": created,
        "schemaFields": fields,
        **extra,
    }


def setup(fake) -> None:
    fake.field_defs[SCHEMA] = [
        {"id": "assayfield_run", "systemName": "processing_run", "name": "Processing run"},
        {"id": "assayfield_well", "systemName": "well", "name": "Well"},
    ]
    fake.results = [
        result("result_a", "RUN-7"),
        result("result_b", "RUN-8", created="2026-11-19T00:00:01Z"),
        result("result_c", "RUN-7", entry=OTHER_ENTRY, created="2026-11-19T00:00:02Z"),
        result("result_p", "RUN-7", entry=None, created="2026-11-19T00:00:03Z"),
        result("result_x", "RUN-7", schema="assaysch_two", created="2026-11-19T00:00:04Z"),
        result("result_z", "RUN-7", archived=True, created="2026-11-19T00:00:05Z"),
    ]


def ids(items: list[dict]) -> list[str]:
    return [item["id"] for item in items]


async def test_groups_matches_by_entry_and_marks_pending(runtime, fake) -> None:
    setup(fake)
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])
    assert found["schema_id"] == SCHEMA
    assert found["scanned"] == 5
    assert found["archived_skipped"] == 1
    assert found["matched"] == 3
    assert [(g["entry_id"], ids(g["results"])) for g in found["entries"]] == [
        (ENTRY_ID, ["result_a"]),
        (OTHER_ENTRY, ["result_c"]),
    ]
    assert found["entry_count"] == 2
    assert ids(found["pending"]) == ["result_p"]
    assert found["pending_count"] == 1
    pending = found["pending"][0]
    assert pending["pending"] is True and pending["status"] == "pending"
    assert pending["entry_id"] is None
    accepted = found["entries"][0]["results"][0]
    assert accepted["status"] == "accepted" and accepted["pending"] is False
    assert accepted["matched_fields"] == {"Processing run": "RUN-7"}
    assert found["complete"] is True and found["truncated"] is False
    assert found["next_token"] is None and "limit_note" not in found
    assert found["where"]["client_side"] is True


async def test_where_accepts_system_name_and_field_id_and_ands_conditions(runtime, fake) -> None:
    setup(fake)
    for token in ("processing_run", "assayfield_run", "processing RUN"):
        found = await find_results(runtime.service, schema=SCHEMA, where=[f"{token}=RUN-7"])
        assert found["matched"] == 3, token
    found = await find_results(
        runtime.service, schema=SCHEMA, where=["Processing run=RUN-7", "Well=B2"]
    )
    assert found["matched"] == 0


async def test_without_where_returns_every_unarchived_result_of_the_schema(runtime, fake) -> None:
    setup(fake)
    found = await find_results(runtime.service, schema=SCHEMA)
    assert found["matched"] == 4
    assert found["where"]["conditions"] == []


async def test_schema_name_is_resolved(runtime, fake) -> None:
    setup(fake)
    found = await find_results(runtime.service, schema="Schema assaysch_abc123")
    assert found["schema_id"] == SCHEMA


async def test_time_project_and_creator_filters_are_sent(runtime, fake) -> None:
    setup(fake)
    fake.results[0]["project"] = {"id": "src_one"}
    fake.results[2]["project"] = {"id": "src_two"}
    fake.results[0]["creator"] = {"id": "ent_fixture1"}
    found = await find_results(
        runtime.service,
        schema=SCHEMA,
        where=["Processing run=RUN-7"],
        created_after="2026-11-19T00:00:00Z",
        created_before="2026-11-19T00:00:03Z",
        project="src_one",
        creator=["fixture_handle_1"],
    )
    sent = [c for c in fake.calls if c.path.endswith("/result/items")][-1].params
    assert sent["schema.eq"] == SCHEMA
    assert sent["createdAt.gte"] == "2026-11-19T00:00:00Z"
    assert sent["createdAt.lte"] == "2026-11-19T00:00:03Z"
    assert sent["project.eq"] == "src_one"
    assert sent["creator.anyOf"] == "ent_fixture1"
    assert sent["sort"] == "createdAt:asc"
    assert ids(found["entries"][0]["results"]) == ["result_a"]
    assert found["filters"]["creator_ids"] == ["ent_fixture1"]
    assert found["entries"][0]["results"][0]["project_id"] == "src_one"


async def test_pages_are_followed_until_the_end(runtime, fake) -> None:
    setup(fake)
    fake.results_page_size = 2
    found = await find_results(runtime.service, schema=SCHEMA, where=["Well=A1"])
    assert found["pages_read"] == 3
    assert found["scanned"] == 5
    assert found["complete"] is True


async def test_max_pages_cuts_the_scan_short_and_cursor_continues_it(runtime, fake) -> None:
    setup(fake)
    fake.results_page_size = 2
    first = await find_results(
        runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"], max_pages=1
    )
    assert first["pages_read"] == 1 and first["scanned"] == 2
    assert first["complete"] is False and first["truncated"] is True
    assert first["next_token"]
    assert "max_pages=1" in first["limit_note"]
    rest = await find_results(
        runtime.service,
        schema=SCHEMA,
        where=["Processing run=RUN-7"],
        cursor=first["next_token"],
    )
    assert rest["complete"] is True
    assert ids(rest["entries"][0]["results"]) == ["result_c"]
    assert ids(rest["pending"]) == ["result_p"]


async def test_repeated_pagination_token_is_an_upstream_error(runtime, fake, monkeypatch) -> None:
    setup(fake)

    async def loop(params, *, cursor=None):
        return {"items": [], "next_token": "same"}

    monkeypatch.setattr(runtime.service, "_result_page", loop)
    with pytest.raises(UpstreamError):
        await find_results(runtime.service, schema=SCHEMA)


async def test_link_and_multi_values_match_and_missing_field_does_not(runtime, fake) -> None:
    setup(fake)
    linked = result("result_l", None)
    linked["schemaFields"] = [
        {
            **field(
                "assayfield_run", {"__typename": "ObjectLinkValue", "value": {"id": "bfi_run7"}}
            ),
        }
    ]
    multi = result("result_m", None)
    multi["schemaFields"] = [field("assayfield_run", ["RUN-6", "RUN-7"])]
    via_link = result("result_k", None)
    via_link["schemaFields"] = [{**field("assayfield_run", None), "linkedEntityId": "con_t1"}]
    own = result("result_o", None)
    own["schemaFields"] = [{**field("assayfield_run", None), "linkedEntityId": "result_o"}]
    missing = result("result_n", None)
    fake.results = [linked, multi, via_link, own, missing]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=bfi_run7"])
    assert ids(found["entries"][0]["results"]) == ["result_l"]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])
    assert ids(found["entries"][0]["results"]) == ["result_m"]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=con_t1"])
    assert ids(found["entries"][0]["results"]) == ["result_k"]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run="])
    got = ids(found["entries"][0]["results"])
    assert "result_o" in got and "result_n" not in got


async def test_v2_style_fields_map_matches_by_system_name(runtime, fake) -> None:
    setup(fake)
    record = result("result_v", None)
    del record["schemaFields"]
    record["fields"] = {"processing_run": {"value": "RUN-7", "displayValue": "RUN-7"}}
    fake.results = [record]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])
    assert ids(found["entries"][0]["results"]) == ["result_v"]


async def test_unknown_where_field_lists_available_fields(runtime, fake) -> None:
    setup(fake)
    with pytest.raises(ValidationError) as caught:
        await find_results(runtime.service, schema=SCHEMA, where=["Nope=1"])
    assert "Processing run" in caught.value.details["available_display_names"]


async def test_ambiguous_where_field_is_refused(runtime, fake) -> None:
    setup(fake)
    fake.field_defs[SCHEMA].append(
        {"id": "assayfield_run2", "systemName": "run_two", "name": "Processing run"}
    )
    with pytest.raises(ValidationError, match="more than one"):
        await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])


async def test_unknown_schema_id_is_not_found(runtime, fake) -> None:
    setup(fake)
    with pytest.raises(NotFoundError):
        await find_results(runtime.service, schema="assaysch_missing")


async def test_unknown_creator_handle_is_not_found(runtime, fake) -> None:
    setup(fake)
    with pytest.raises(NotFoundError):
        await find_results(runtime.service, schema=SCHEMA, creator=["nobody_here"])


async def test_pending_v2_uploads_are_found_and_marked(runtime, fake) -> None:
    setup(fake)
    fake.assay_results = [
        {
            "id": "00000000-0000-4000-8000-000000000001",
            "v3Id": "result_up1",
            "entryId": None,
            "createdAt": "2026-11-20T00:00:00Z",
            "schema": {"id": SCHEMA},
            "fields": {"processing_run": {"value": "RUN-7"}},
        }
    ]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])
    assert "result_up1" in ids(found["pending"])


async def test_entry_ref_shape_groups_by_entry(runtime, fake) -> None:
    setup(fake)
    record = result("result_e", "RUN-7")
    del record["entryId"]
    record["entry"] = {"__typename": "DocumentLikeRef", "id": OTHER_ENTRY}
    fake.results = [record]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])
    assert found["entries"][0]["entry_id"] == OTHER_ENTRY


async def test_result_without_schema_fields_and_archived_by_record(runtime, fake) -> None:
    setup(fake)
    bare = {"id": "result_bare", "schemaId": SCHEMA, "entryId": ENTRY_ID}
    archived = result("result_ar", "RUN-7", archiveRecord={"reason": "x"})
    fake.results = [bare, archived]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])
    assert found["matched"] == 0 and found["archived_skipped"] == 1


async def test_field_definition_given_as_string_and_odd_values(runtime, fake) -> None:
    setup(fake)
    record = result("result_s", None)
    record["schemaFields"] = [
        {"fieldDefinition": "assayfield_run", "value": {"n": 1}},
        "junk",
        {"value": text("x")},
    ]
    fake.results = [record]
    found = await find_results(runtime.service, schema=SCHEMA, where=['Processing run={"n": 1}'])
    assert found["matched"] == 1
    found = await find_results(runtime.service, schema=SCHEMA, where=["Well=x"])
    assert found["matched"] == 0


async def test_schema_name_without_id_is_upstream_error(runtime, fake, monkeypatch) -> None:
    setup(fake)

    async def no_id(name, *, kind=None):
        return {"schema": {}}

    monkeypatch.setattr(runtime.service, "find_schema", no_id)
    with pytest.raises(UpstreamError):
        await find_results(runtime.service, schema="Some schema")


async def test_schema_named_like_an_id_and_fields_map_by_id(runtime, fake) -> None:
    setup(fake)
    record = result("result_i", None)
    record["schemaFields"] = {"assayfield_run": {"value": "RUN-7"}}
    fake.results = [record]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])
    assert found["matched"] == 1


async def test_archived_field_definition_label_falls_back(runtime, fake) -> None:
    setup(fake)
    fake.field_defs[SCHEMA][0] = {"id": "assayfield_run"}
    found = await find_results(runtime.service, schema=SCHEMA, where=["assayfield_run=RUN-7"])
    assert found["entries"][0]["results"][0]["matched_fields"] == {"assayfield_run": "RUN-7"}
    assert found["schema_name"] == f"Schema {SCHEMA}"


async def test_project_id_string_on_record(runtime, fake) -> None:
    setup(fake)
    fake.results[0]["projectId"] = "src_one"
    found = await find_results(runtime.service, schema=SCHEMA, project="src_one")
    assert ids(found["entries"][0]["results"]) == ["result_a"]


async def test_creator_given_as_string_and_duplicates(runtime, fake) -> None:
    setup(fake)
    found = await find_results(runtime.service, schema=SCHEMA, creator="ent_fixture1")
    assert found["filters"]["creator_ids"] == ["ent_fixture1"]
    found = await find_results(
        runtime.service, schema=SCHEMA, creator=["ent_fixture1", "ent_fixture1", " "]
    )
    assert found["filters"]["creators"] == ["ent_fixture1"]


async def test_non_dict_items_are_upstream_error(runtime, fake, monkeypatch) -> None:
    setup(fake)

    async def odd(params, *, cursor=None):
        return {"items": ["junk", fake.results[0]], "next_token": None}

    monkeypatch.setattr(runtime.service, "_result_page", odd)
    with pytest.raises(UpstreamError, match="unexpected result list"):
        await find_results(runtime.service, schema=SCHEMA)


async def test_cursor_equal_to_next_token_is_a_repeated_token(runtime, fake, monkeypatch) -> None:
    setup(fake)
    from benchling_tools.results_find import _encode_cursor

    cursor = _encode_cursor(
        {"v3": "tok", "v3_done": False, "v2": None, "v2_done": False, "seen": []}
    )

    async def same(params, *, cursor=None):
        return {"items": [], "next_token": "tok"}

    monkeypatch.setattr(runtime.service, "_result_page", same)
    with pytest.raises(UpstreamError):
        await find_results(runtime.service, schema=SCHEMA, cursor=cursor)


async def test_field_with_several_values_reports_list_and_null(runtime, fake) -> None:
    setup(fake)
    multi = result("result_m", None)
    multi["schemaFields"] = [field("assayfield_run", ["RUN-6", "RUN-7"])]
    empty = result("result_z2", None)
    empty["schemaFields"] = [field("assayfield_run", None)]
    fake.results = [multi, empty]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])
    assert found["entries"][0]["results"][0]["matched_fields"] == {
        "Processing run": ["RUN-6", "RUN-7"]
    }
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run="])
    assert found["entries"][0]["results"][0]["matched_fields"] == {"Processing run": None}


async def test_match_on_later_of_value_and_linked_id(runtime, fake) -> None:
    setup(fake)
    record = result("result_b2", None)
    record["schemaFields"] = [{**field("assayfield_run", text("shown")), "linkedEntityId": "x"}]
    dup = result("result_d", None)
    dup["schemaFields"] = [{**field("assayfield_run", text("y")), "linkedEntityId": "y"}]
    fake.results = [record, dup]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=x"])
    assert ids(found["entries"][0]["results"]) == ["result_b2"]


async def test_schema_without_name(runtime, fake, monkeypatch) -> None:
    setup(fake)
    original = runtime.service.get_schema

    async def nameless(schema_id, *, kind=None):
        detail = await original(schema_id, kind=kind)
        detail["schema"] = {}
        detail["field_definitions"] = None
        return detail

    monkeypatch.setattr(runtime.service, "get_schema", nameless)
    found = await find_results(runtime.service, schema=SCHEMA)
    assert found["schema_name"] is None


async def test_unlabeled_field_definition_has_empty_label(runtime, fake) -> None:
    setup(fake)
    fake.field_defs[SCHEMA].append({"name": "Blank"})
    record = result("result_u", None)
    fake.results = [record]
    with pytest.raises(ValidationError):
        await find_results(runtime.service, schema=SCHEMA, where=["=x"])


async def test_definition_without_any_label(runtime, fake, monkeypatch) -> None:
    setup(fake)
    original = runtime.service.get_schema

    async def unlabeled(schema_id, *, kind=None):
        detail = await original(schema_id, kind=kind)
        detail["field_definitions"] = [{"systemName": "processing_run"}, "junk"]
        return detail

    monkeypatch.setattr(runtime.service, "get_schema", unlabeled)
    record = result("result_q", None)
    del record["schemaFields"]
    record["fields"] = {"processing_run": "RUN-7"}
    fake.results = [record]
    found = await find_results(runtime.service, schema=SCHEMA, where=["processing_run=RUN-7"])
    assert found["entries"][0]["results"][0]["matched_fields"] == {"processing_run": "RUN-7"}


async def test_v2_map_without_the_field_does_not_match(runtime, fake) -> None:
    setup(fake)
    record = result("result_v", None)
    del record["schemaFields"]
    record["fields"] = {"well": {"value": "A1"}}
    fake.results = [record]
    found = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])
    assert found["matched"] == 0


async def test_schema_of_another_kind_is_refused(runtime, fake) -> None:
    setup(fake)
    with pytest.raises(ValidationError, match="result schema"):
        await find_results(runtime.service, schema="runsch_abc")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"schema": ""},
        {"schema": SCHEMA, "created_after": "yesterday"},
        {"schema": SCHEMA, "created_before": "  "},
        {"schema": SCHEMA, "created_after": 5},
        {"schema": SCHEMA, "max_pages": 0},
        {"schema": SCHEMA, "max_pages": 201},
        {"schema": SCHEMA, "max_pages": True},
        {"schema": SCHEMA, "cursor": ""},
        {"schema": SCHEMA, "project": " "},
        {"schema": SCHEMA, "creator": ["ent_bad-id"]},
        {"schema": SCHEMA, "creator": [3]},
        {"schema": SCHEMA, "where": ["novalue"]},
    ],
)
async def test_bad_input_is_a_validation_error(runtime, fake, kwargs) -> None:
    setup(fake)
    with pytest.raises(ValidationError):
        await find_results(runtime.service, **kwargs)


def test_cli_prints_grouped_json(benchling_env, fake, monkeypatch) -> None:
    setup(fake)
    monkeypatch.setattr(cli, "Runtime", lambda environment: runtime_for(fake, environment))
    output = CliRunner().invoke(
        cli.app,
        [
            "results",
            "find",
            "--schema",
            SCHEMA,
            "--where",
            "Processing run=RUN-7",
            "--env",
            "sandbox",
        ],
    )
    assert output.exit_code == 0, output.output
    data = json.loads(output.stdout)["data"]
    assert data["entry_count"] == 2 and data["pending_count"] == 1


def test_cli_requires_schema(benchling_env) -> None:
    output = CliRunner().invoke(cli.app, ["results", "find", "--env", "sandbox"])
    assert output.exit_code != 0


async def test_mcp_tool_matches_cli(benchling_env, fake, monkeypatch) -> None:
    setup(fake)
    monkeypatch.setattr(cli, "Runtime", lambda environment: runtime_for(fake, environment))
    from benchling_tools.runtime import RuntimePool

    pool = RuntimePool(runtimes={"sandbox": runtime_for(fake)})
    async with Client(build_mcp_server(pool)._mcp_server) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert "results_find" in tools
        assert tools["results_find"].annotations.readOnlyHint is True
        reply = await client.call_tool(
            "results_find",
            {"env": "sandbox", "schema": SCHEMA, "where": ["Processing run=RUN-7"]},
        )
    data = json.loads(reply.content[0].text)["data"]
    cli_reply = await asyncio.to_thread(
        lambda: CliRunner().invoke(
            cli.app,
            [
                "results",
                "find",
                "--schema",
                SCHEMA,
                "--where",
                "Processing run=RUN-7",
                "--env",
                "sandbox",
            ],
        )
    )
    assert data == json.loads(cli_reply.stdout)["data"]


def v2_pending(v2_id: str, v3_id: str | None, run: str, **extra: object) -> dict:
    record = {
        "id": v2_id,
        "entryId": None,
        "createdAt": "2026-11-20T00:00:00Z",
        "schema": {"id": SCHEMA},
        "fields": {"processing_run": {"value": run}},
        **extra,
    }
    if v3_id is not None:
        record["v3Id"] = v3_id
    return record


async def test_v2_pending_records_respect_project_creator_and_duplicates(runtime, fake) -> None:
    setup(fake)
    fake.results[3]["id"] = "result_p"
    fake.assay_results = [
        v2_pending("v2-dup", "result_p", "RUN-7"),  # already listed by the V3 list
        v2_pending("v2-accepted", "result_acc", "RUN-7", entryId=ENTRY_ID),
        v2_pending("v2-proj", "result_proj", "RUN-7", projectId="src_two"),
        v2_pending(
            "v2-creator", "result_creator", "RUN-7", projectId="src_one", creator={"id": "ent_x"}
        ),
        v2_pending("v2-keep", None, "RUN-7", projectId="src_one", creator={"id": "ent_fixture1"}),
        v2_pending("result_p", "result_other_v3", "RUN-7"),  # same V2 id already seen
    ]
    found = await find_results(
        runtime.service,
        schema=SCHEMA,
        where=["Processing run=RUN-7"],
        project="src_one",
        creator=["ent_fixture1"],
    )
    pending = {item["id"]: item for item in found["pending"]}
    assert "result_proj" not in pending and "result_creator" not in pending
    assert "result_acc" not in pending
    assert pending["v2-keep"]["v2_id"] == "v2-keep"
    assert pending["v2-keep"]["pending"] is True


async def test_v2_pending_scan_pages_and_can_be_cut_short(runtime, fake) -> None:
    setup(fake)
    fake.results = []
    fake.assay_result_page_size = 1
    fake.assay_results = [v2_pending(f"v2-{n}", f"result_v{n}", "RUN-7") for n in range(3)]
    cut = await find_results(
        runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"], max_pages=2
    )
    assert cut["truncated"] is True and cut["v2_pending_pages_read"] == 2
    assert len(cut["pending"]) == 2
    rest = await find_results(
        runtime.service,
        schema=SCHEMA,
        where=["Processing run=RUN-7"],
        cursor=cut["next_token"],
    )
    assert rest["complete"] is True
    assert ids(rest["pending"]) == ["result_v2"]
    assert rest["pages_read"] == 0


async def test_v2_scan_cut_short_during_v3_phase_resumes_v2_from_start(runtime, fake) -> None:
    setup(fake)
    fake.results_page_size = 2
    fake.assay_results = [v2_pending("v2-1", "result_v1", "RUN-7")]
    first = await find_results(
        runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"], max_pages=1
    )
    assert first["truncated"] is True and first["v2_pending_pages_read"] == 0
    rest = await find_results(
        runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"], cursor=first["next_token"]
    )
    assert rest["complete"] is True
    assert "result_v1" in ids(rest["pending"])


async def test_v2_time_filters_are_sent(runtime, fake) -> None:
    setup(fake)
    await find_results(
        runtime.service,
        schema=SCHEMA,
        created_after="2026-11-19T00:00:00Z",
        created_before="2026-11-21T00:00:00Z",
    )
    sent = [c for c in fake.calls if c.path.endswith("/assay-results")][-1].params
    assert sent["schemaId"] == SCHEMA
    assert sent["createdAt.gte"] == "2026-11-19T00:00:00Z"
    assert sent["createdAt.lte"] == "2026-11-21T00:00:00Z"


def stub_v2(monkeypatch, runtime, payloads: list[dict]) -> None:
    original = runtime.service.api.request
    queue = list(payloads)

    async def request(method, path, **kwargs):
        if path == "/assay-results" and kwargs.get("version") == 2:
            return queue.pop(0) if len(queue) > 1 else queue[0]
        return await original(method, path, **kwargs)

    monkeypatch.setattr(runtime.service.api, "request", request)


async def test_v2_malformed_list_is_upstream_error(runtime, fake, monkeypatch) -> None:
    setup(fake)
    stub_v2(monkeypatch, runtime, [{"assayResults": "nope"}])
    with pytest.raises(UpstreamError):
        await find_results(runtime.service, schema=SCHEMA)


async def test_v2_repeated_token_is_upstream_error(runtime, fake, monkeypatch) -> None:
    setup(fake)
    stub_v2(monkeypatch, runtime, [{"assayResults": [], "nextToken": "again"}])
    with pytest.raises(UpstreamError):
        await find_results(runtime.service, schema=SCHEMA)


async def test_bad_cursors_are_validation_errors(runtime, fake) -> None:
    import base64

    setup(fake)
    other = base64.urlsafe_b64encode(b'{"kind": "other"}').decode()
    listing_json = base64.urlsafe_b64encode(b"[1]").decode()
    for cursor in ("", "tok", other, listing_json):
        with pytest.raises(ValidationError):
            await find_results(runtime.service, schema=SCHEMA, cursor=cursor)


async def test_continued_scan_does_not_repeat_pending_result_from_v3(runtime, fake) -> None:
    setup(fake)
    fake.results = [
        result("result_p1", "RUN-7", entry=None, created="2026-11-19T00:00:01Z"),
        result("result_a", "RUN-7", created="2026-11-19T00:00:02Z"),
        result("result_b", "RUN-7", created="2026-11-19T00:00:03Z"),
    ]
    fake.results_page_size = 1
    fake.assay_results = [v2_pending("v2-p1", "result_p1", "RUN-7")]
    token = None
    pending: list[str] = []
    for _ in range(6):
        page = await find_results(
            runtime.service,
            schema=SCHEMA,
            where=["Processing run=RUN-7"],
            max_pages=1,
            cursor=token,
        )
        pending += ids(page["pending"])
        token = page["next_token"]
        if token is None:
            break
    assert pending == ["result_p1"]


async def test_v3_list_missing_items_is_upstream_error(runtime, fake) -> None:
    setup(fake)
    original = runtime.service.api.request

    async def missing(method, path, **kwargs):
        payload = await original(method, path, **kwargs)
        if path == "/result/items" and isinstance(payload, dict):
            payload = dict(payload)
            payload.pop("items", None)
        return payload

    runtime.service.api.request = missing
    with pytest.raises(UpstreamError, match="unexpected result list"):
        await find_results(runtime.service, schema=SCHEMA)


async def test_v3_list_with_empty_items_is_a_complete_empty_scan(runtime, fake) -> None:
    setup(fake)
    fake.results = []
    fake.assay_results = []
    found = await find_results(runtime.service, schema=SCHEMA)
    assert found["scanned"] == 0
    assert found["matched"] == 0
    assert found["complete"] is True


async def test_v3_list_that_is_not_a_list_is_upstream_error(runtime, fake, monkeypatch) -> None:
    setup(fake)
    for bad in ("nope", None, {"id": "result_a"}):

        async def odd(params, *, cursor=None, bad=bad):
            return {"items": bad, "next_token": None}

        monkeypatch.setattr(runtime.service, "_result_page", odd)
        with pytest.raises(UpstreamError, match="unexpected result list"):
            await find_results(runtime.service, schema=SCHEMA)


async def test_cursor_with_wrong_field_types_is_a_validation_error(runtime, fake) -> None:
    import base64

    setup(fake)
    for state in (
        {"kind": "results_find", "v3": 5},
        {"kind": "results_find", "v2": ["x"]},
        {"kind": "results_find", "v3_done": "yes"},
        {"kind": "results_find", "seen": "result_a"},
        {"kind": "results_find", "seen": [1]},
    ):
        cursor = base64.urlsafe_b64encode(json.dumps(state).encode()).decode()
        with pytest.raises(ValidationError):
            await find_results(runtime.service, schema=SCHEMA, cursor=cursor)


async def test_where_edge_cases_equals_empty_repeated_case_and_non_strings(runtime, fake) -> None:
    setup(fake)
    fake.field_defs[SCHEMA].extend(
        [
            {"id": "sf_formula", "name": "Formula", "systemName": "formula"},
            {"id": "sf_count", "name": "Count", "systemName": "count"},
            {"id": "sf_flag", "name": "Flag", "systemName": "flag"},
            {"id": "sf_meta", "name": "Meta", "systemName": "meta"},
            {"id": "sf_note", "name": "Note", "systemName": "note"},
        ]
    )
    rec = result("result_edge", "RUN-EQ", entry="etr_1")
    rec["schemaFields"].extend(
        [
            field("sf_formula", text("a=b=c")),
            field("sf_count", 42),
            field("sf_flag", True),
            field("sf_meta", {"k": "v"}),
            field("sf_note", text("")),
        ]
    )
    fake.results = [rec]

    # Value containing '=', empty value, numeric/bool values, repeated matching --where
    found = await find_results(
        runtime.service,
        schema=SCHEMA,
        where=[
            "Formula=a=b=c",
            "Note=",
            "Count=42",
            "Flag=true",
            "Processing run=RUN-EQ",
            "Processing run=RUN-EQ",
        ],
    )
    assert found["matched"] == 1

    # Case sensitivity: exact case required
    wrong_case = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=run-eq"])
    assert wrong_case["matched"] == 0

    # Contradictory repeated --where on same field matches nothing
    contradiction = await find_results(
        runtime.service,
        schema=SCHEMA,
        where=["Processing run=RUN-EQ", "Processing run=OTHER"],
    )
    assert contradiction["matched"] == 0


async def test_max_pages_one_exact_end_vs_truncated_and_empty_schema(runtime, fake) -> None:
    setup(fake)
    for bad_schema in ("", "   "):
        with pytest.raises(ValidationError):
            await find_results(runtime.service, schema=bad_schema)

    # Malformed cursor fails before any HTTP request
    before_reqs = len(fake.calls)
    with pytest.raises(ValidationError):
        await find_results(runtime.service, schema=SCHEMA, cursor="not-valid")
    assert len(fake.calls) == before_reqs

    # Exact end at max_pages=1 (1 result with page_size=1 -> no nextToken)
    fake.results = [result("result_only", "RUN-1", entry="etr_1")]
    fake.results_page_size = 1
    exact = await find_results(runtime.service, schema=SCHEMA, max_pages=1)
    assert exact["complete"] is True
    assert exact["truncated"] is False
    assert exact["next_token"] is None

    # Truncated at max_pages=1 (2 results with page_size=1 -> nextToken set)
    fake.results.append(result("result_second", "RUN-1", entry="etr_1"))
    cut = await find_results(runtime.service, schema=SCHEMA, max_pages=1)
    assert cut["complete"] is False
    assert cut["truncated"] is True
    assert cut["next_token"] is not None


async def test_results_find_uncovered_branches_dedup_and_non_string_ids(runtime, fake) -> None:
    from benchling_tools.results_find import _Fields, _named_values

    assert _Fields.label({}) == ""
    assert _named_values({"fields": {123: "skip", "ok": "yes"}}) == {"ok": ["yes"]}

    setup(fake)
    # V3 record with missing/non-string id still matches cleanly
    no_id_v3 = result("result_tmp", "RUN-9", entry="etr_1")
    no_id_v3["id"] = None
    fake.results = [no_id_v3]

    # V2 pending records: duplicate V2 id (no v3Id) and a record with non-string id
    dup_v2 = v2_pending("v2-only-1", None, "RUN-9")
    no_id_v2 = {**v2_pending("v2-none", None, "RUN-9"), "id": None}
    fake.assay_results = [dup_v2, dict(dup_v2), no_id_v2]

    out = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-9"])
    assert out["matched"] == 3
    assert [item["id"] for item in out["pending"]] == ["v2-only-1", None]


async def test_results_find_sorts_by_created_at_populates_item_fields_and_counts_archived(
    runtime, fake
) -> None:
    setup(fake)
    fake.results = [
        result(
            "result_late",
            "RUN-7",
            entry=ENTRY_ID,
            created="2026-11-19T00:05:00Z",
            creator={"id": "ent_u1"},
            projectId="src_p1",
        ),
        result(
            "result_early",
            "RUN-7",
            entry=ENTRY_ID,
            created="2026-11-19T00:01:00Z",
            creator={"id": "ent_u2"},
            project={"id": "src_p2"},
        ),
        result("result_arch1", "RUN-7", archived=True, created="2026-11-19T00:02:00Z"),
        result("result_arch2", "RUN-7", archived=True, created="2026-11-19T00:03:00Z"),
    ]
    out = await find_results(runtime.service, schema=SCHEMA, where=["Processing run=RUN-7"])
    assert out["archived_skipped"] == 2
    assert ids(out["entries"][0]["results"]) == ["result_early", "result_late"]
    first = out["entries"][0]["results"][0]
    second = out["entries"][0]["results"][1]
    assert first["v3_id"] == "result_early"
    assert first["created_at"] == "2026-11-19T00:01:00Z"
    assert first["creator_id"] == "ent_u2"
    assert first["project_id"] == "src_p2"
    assert second["creator_id"] == "ent_u1"
    assert second["project_id"] == "src_p1"


async def test_results_find_v2_pending_paging_cursor_resume_and_counts(runtime, fake) -> None:
    setup(fake)
    fake.results = [result("result_acc", "RUN-7", entry=ENTRY_ID)]
    # First record is already accepted in V3 (same v3Id), second does not match, third & fourth are pending matches
    fake.assay_results = [
        v2_pending("v2-dup", "result_acc", "RUN-7"),
        v2_pending("v2-miss", None, "RUN-OTHER"),
        v2_pending("v2-p1", None, "RUN-7"),
        v2_pending("v2-p2", None, "RUN-7"),
    ]
    fake.assay_result_page_size = 2

    page1 = await find_results(
        runtime.service,
        schema=SCHEMA,
        where=["Processing run=RUN-7"],
        max_pages=1,
    )
    # max_pages=1 scans 1 v3 page + 1 v2 page, leaving page 2 of v2 pending
    assert page1["v2_pending_scanned"] == 2
    assert page1["complete"] is False
    assert page1["next_token"] is not None

    page2 = await find_results(
        runtime.service,
        schema=SCHEMA,
        where=["Processing run=RUN-7"],
        cursor=page1["next_token"],
        max_pages=2,
    )
    assert page2["v2_pending_scanned"] == 2
    assert page2["complete"] is True
    assert ids(page2["pending"]) == ["v2-p1", "v2-p2"]


async def test_results_find_max_pages_limit_cursor_padding_schema_kind_and_schema_values(
    runtime, fake, monkeypatch
) -> None:
    import base64

    from benchling_tools.results_find import MAX_PAGES_LIMIT, _cursor_state, _schema_values

    setup(fake)
    fake.results = []
    # Exact upper bound MAX_PAGES_LIMIT is accepted
    res = await find_results(runtime.service, schema=SCHEMA, max_pages=MAX_PAGES_LIMIT)
    assert res["max_pages"] == MAX_PAGES_LIMIT

    # Cursor whose unpadded base64 length % 4 == 3 exercises -len % 4 == 1 padding
    raw_bytes = json.dumps(
        {
            "kind": "results_find",
            "v3": "a",
            "v3_done": False,
            "v2": None,
            "v2_done": True,
            "seen": [],
        }
    ).encode()
    while len(raw_bytes) % 3 != 2:
        raw_bytes += b" "
    token = base64.urlsafe_b64encode(raw_bytes).decode().rstrip("=")
    assert len(token) % 4 == 3
    decoded = _cursor_state(token)
    assert decoded["v3"] == "a"
    assert decoded["v2_done"] is True

    # _schema_values skips non-dict and non-matching items without breaking
    vals = _schema_values(
        {
            "schemaFields": [
                "not-a-dict",
                {"fieldDefinition": {}, "value": "skip"},
                {"fieldDefinition": {"id": "target"}, "value": "found"},
            ]
        }
    )
    assert vals == {"target": ["found"]}

    # Schema lookup by name passes kind="result"
    seen_kinds: list[object] = []

    async def spy_find(ref: str, *, kind: str | None = None):
        seen_kinds.append(kind)
        return {"schema": {"id": SCHEMA, "name": ref}}

    monkeypatch.setattr(runtime.service, "find_schema", spy_find)
    await find_results(runtime.service, schema="Assay Result Schema")
    assert seen_kinds == ["result"]


async def _mcp_max_pages(pool, value: object) -> tuple[bool, object]:
    """Call results_find over MCP; return (accepted, max_pages used or None)."""
    async with Client(build_mcp_server(pool)._mcp_server) as client:
        reply = await client.call_tool(
            "results_find", {"env": "sandbox", "schema": SCHEMA, "max_pages": value}
        )
    if reply.structuredContent is None:
        return False, None
    body = reply.structuredContent
    return bool(body["ok"]), body["data"]["max_pages"] if body["ok"] else None


def _cli_max_pages(value: str) -> tuple[bool, object]:
    output = CliRunner().invoke(
        cli.app,
        ["results", "find", "--schema", SCHEMA, "--max-pages", value, "--env", "sandbox"],
    )
    body = json.loads(output.stdout)
    return bool(body["ok"]), body["data"]["max_pages"] if body["ok"] else None


@pytest.mark.parametrize(
    ("cli_text", "mcp_value", "accepted", "used"),
    [
        ("1", 1, True, 1),
        ("1_0", "1_0", True, 10),
        ("+2", "+2", True, 2),
        ("٢", "٢", True, 2),
        ("true", True, False, None),
        ("false", False, False, None),
        ("5.0", 5.0, False, None),
        ("5.0", "5.0", False, None),
        ("1e1", "1e1", False, None),
    ],
)
async def test_mcp_max_pages_accepts_what_the_cli_accepts(
    benchling_env,
    fake,
    monkeypatch,
    cli_text: str,
    mcp_value: object,
    accepted: bool,
    used: object,
) -> None:
    from benchling_tools.runtime import RuntimePool

    setup(fake)
    monkeypatch.setattr(cli, "Runtime", lambda environment: runtime_for(fake, environment))
    pool = RuntimePool(runtimes={"sandbox": runtime_for(fake)})
    cli_result = await asyncio.to_thread(_cli_max_pages, cli_text)
    mcp_result = await _mcp_max_pages(pool, mcp_value)
    assert cli_result == (accepted, used)
    assert mcp_result == cli_result
    assert fake.writes() == []


def _serve_pages(runtime, path_target: str, pages: list) -> None:
    """Return ``pages`` in order for ``path_target`` (the last one repeats)."""
    original = runtime.service.api.request
    state = {"n": 0}

    async def wrapped(method, path, **kwargs):
        if path == path_target:
            index = min(state["n"], len(pages) - 1)
            state["n"] += 1
            return pages[index]
        return await original(method, path, **kwargs)

    runtime.service.api.request = wrapped


async def test_v3_list_record_that_is_not_an_object_is_upstream_error(runtime, fake) -> None:
    setup(fake)
    for bad in ("junk", None, ["result_a"]):
        _serve_pages(runtime, "/result/items", [{"items": [result("result_a", "RUN-7"), bad]}])
        with pytest.raises(UpstreamError, match="unexpected result list"):
            await find_results(runtime.service, schema=SCHEMA)


async def test_v3_and_v2_next_token_that_is_not_a_string_is_upstream_error(runtime, fake) -> None:
    for path, key, record in (
        ("/result/items", "items", result("result_a", "RUN-7")),
        ("/assay-results", "assayResults", {"id": "v2-1", "schemaId": SCHEMA, "fields": {}}),
    ):
        for bad in (0, False, 5, ["a"], {"a": 1}):
            setup(fake)
            fake.assay_results = []
            _serve_pages(runtime, path, [{key: [record], "nextToken": bad}, {key: []}])
            with pytest.raises(UpstreamError, match="pagination token that is not a string"):
                await find_results(runtime.service, schema=SCHEMA)


async def test_empty_string_next_token_still_ends_the_scan(runtime, fake) -> None:
    setup(fake)
    fake.assay_results = []
    _serve_pages(
        runtime, "/result/items", [{"items": [result("result_a", "RUN-7")], "nextToken": ""}]
    )
    found = await find_results(runtime.service, schema=SCHEMA)
    assert found["scanned"] == 1
    assert found["complete"] is True


def _all_ids(page: dict) -> list[str]:
    found = [item["id"] for group in page["entries"] for item in group["results"]]
    return found + ids(page["pending"])


async def test_continued_scan_repeats_and_drops_nothing_with_pending_results(runtime, fake) -> None:
    setup(fake)
    fake.results = [
        result(
            f"result_{i}",
            "RUN-7",
            entry=None if i in (1, 4) else ENTRY_ID,
            created=f"2026-11-19T00:00:{i:02d}Z",
        )
        for i in range(7)
    ]
    fake.results_page_size = 2
    fake.assay_result_page_size = 1
    fake.assay_results = [
        v2_pending("v2-p1", "result_1", "RUN-7"),
        v2_pending("v2-p4", "result_4", "RUN-7"),
        *(v2_pending(f"v2-x{j}", f"result_x{j}", "RUN-7") for j in range(3)),
    ]
    where = ["Processing run=RUN-7"]
    full = await find_results(runtime.service, schema=SCHEMA, where=where)
    assert full["complete"] is True
    expected = sorted(_all_ids(full))
    assert len(expected) == len(set(expected)) == 10
    for max_pages in (1, 2, 3):
        token = None
        collected: list[str] = []
        for _ in range(30):
            page = await find_results(
                runtime.service,
                schema=SCHEMA,
                where=where,
                max_pages=max_pages,
                cursor=token,
            )
            collected += _all_ids(page)
            token = page["next_token"]
            if token is None:
                break
        assert token is None
        assert sorted(collected) == expected


async def test_cursor_missing_a_key_is_a_validation_error_before_any_request(runtime, fake) -> None:
    import base64

    from benchling_tools.results_find import _encode_cursor

    setup(fake)
    fake.results_page_size = 2
    first = await find_results(runtime.service, schema=SCHEMA, max_pages=1)
    token = first["next_token"]
    state = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    assert set(state) == {"kind", "v3", "v2", "v3_done", "v2_done", "seen"}
    for key in ("v3", "v2", "v3_done", "v2_done", "seen"):
        cursor = _encode_cursor({k: v for k, v in state.items() if k != key})
        before = len(fake.calls)
        with pytest.raises(ValidationError, match="not a next_token"):
            await find_results(runtime.service, schema=SCHEMA, cursor=cursor)
        assert len(fake.calls) == before
    # The unchanged token still continues the scan.
    rest = await find_results(runtime.service, schema=SCHEMA, cursor=token)
    assert rest["complete"] is True


async def test_upstream_error_partway_through_a_scan_is_not_a_partial_success(
    runtime, fake
) -> None:
    for path in ("/result/items", "/assay-results"):
        setup(fake)
        fake.results_page_size = 2
        fake.assay_result_page_size = 1
        fake.assay_results = [v2_pending(f"v2-x{j}", f"result_x{j}", "RUN-7") for j in range(3)]
        fake.fail("GET", path, 500, skip=1, times=10)
        with pytest.raises(UpstreamError):
            await find_results(runtime.service, schema=SCHEMA)
        fake.faults.clear()
    setup(fake)
    fake.results_page_size = 2
    first = await find_results(runtime.service, schema=SCHEMA, max_pages=1)
    fake.fail("GET", "/result/items", 503, times=10)
    with pytest.raises(UpstreamError):
        await find_results(runtime.service, schema=SCHEMA, cursor=first["next_token"])


async def test_cursor_with_every_key_but_a_bad_seen_is_a_validation_error(runtime, fake) -> None:
    from benchling_tools.results_find import _encode_cursor

    setup(fake)
    base = {"kind": "results_find", "v3": None, "v2": None, "v3_done": True, "v2_done": True}
    for seen in ("result_a", [1], ["result_a", None], {"result_a": True}):
        before = len(fake.calls)
        with pytest.raises(ValidationError, match="not a next_token"):
            await find_results(
                runtime.service, schema=SCHEMA, cursor=_encode_cursor({**base, "seen": seen})
            )
        assert len(fake.calls) == before
    # A seen list of strings is accepted.
    done = await find_results(
        runtime.service, schema=SCHEMA, cursor=_encode_cursor({**base, "seen": ["result_a"]})
    )
    assert done["complete"] is True


async def test_older_results_list_still_reads_a_missing_items_key_as_empty(runtime, fake) -> None:
    setup(fake)
    _serve_pages(runtime, "/result/items", [{"nextToken": None}])
    page = await runtime.service.list_results(schema_id=SCHEMA)
    assert page["items"] == []


async def test_mcp_max_pages_schema_says_integer(runtime, fake) -> None:
    from benchling_tools.runtime import RuntimePool

    pool = RuntimePool(runtimes={"sandbox": runtime_for(fake)})
    tools = {tool.name: tool for tool in await build_mcp_server(pool).list_tools()}
    schema = tools["results_find"].inputSchema["properties"]["max_pages"]
    assert schema["type"] == "integer"
