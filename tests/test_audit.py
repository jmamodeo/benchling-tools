"""Audit-log reads and local history export against the fake API. All ids are synthetic."""

from __future__ import annotations

import asyncio
import csv
import json
import re
from typing import Any

import pytest
from fake_benchling import ENTRY_ID
from typer.testing import CliRunner

from benchling_tools import audit, cli
from benchling_tools.errors import AccessError, NotFoundError, ValidationError

RESULT_ID = "result_synthetic1"


def record(n: int, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "__typename": "AuditLog",
        "id": f"audit_{n:03d}",
        "createdAt": f"2026-06-{10 + n:02d}T12:00:00Z",
        "action": "Updated field",
        "eventDescription": f"Changed field {n}",
        "userName": "Example User",
        "userHandle": "example",
        "userId": "ent_user1",
        "delegateUser": None,
        "clientName": "Benchling",
        "clientId": None,
        "item": "Example entry",
        "itemId": ENTRY_ID,
        "itemType": "Entry",
        "itemDeveloperId": "EXP-1",
        "oldValue": "a",
        "newValue": "b",
        "reasonCode": None,
        "reasonComment": None,
        "electronicallySigned": "No",
        "transactionId": f"txn_{n}",
        "ipAddress": "192.0.2.1",
        "parentItem1": None,
        "parentItem1Type": None,
    }
    base.update(overrides)
    return base


HISTORY = [
    record(1, action="Created", oldValue=None),
    record(2),
    record(
        3, userId="ent_user2", userHandle="other", userName="Other User", clientName="Example App"
    ),
    record(4, itemId=RESULT_ID, itemType="Result", item="Example result"),
    record(5, action="Archived", reasonCode="cleanup"),
]


def load(fake) -> None:
    fake.audit_log = [dict(r) for r in HISTORY]


def run(args: list[str]) -> tuple[int, dict[str, Any]]:
    result = CliRunner().invoke(cli.app, args, env={"NO_COLOR": "1", "TERM": "dumb"})
    return result.exit_code, json.loads(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", result.stdout))


async def test_list_sends_server_side_filters(runtime, fake) -> None:
    load(fake)
    page = await audit.list_audit_log(
        runtime.service,
        objects=[ENTRY_ID],
        actions=["Created", "Archived"],
        users=["ent_user1"],
        reason_codes=["cleanup"],
        created_after="2026-06-01",
        created_before="2026-06-30",
        sort="created-desc",
        limit=10,
    )
    assert fake.calls[-1].params == {
        "pageSize": "10",
        "sort": "createdAt:desc",
        "action.anyOf": "Created,Archived",
        "userId.anyOf": "ent_user1",
        "reasonCode.anyOf": "cleanup",
        "createdAt.gte": "2026-06-01T00:00:00Z",
        "createdAt.lte": "2026-06-30T23:59:59Z",
        "objectId.anyOf": ENTRY_ID,
    }
    assert [r["audit_log_id"] for r in page["items"]] == ["audit_005"]
    assert page["next_token"] is None
    assert page["objects"][0]["object_id"] == ENTRY_ID
    assert page["filters"]["sort"] == "createdAt:desc"


async def test_list_pages_with_cursor_and_summarizes(runtime, fake) -> None:
    load(fake)
    first = await audit.list_audit_log(runtime.service, objects=[ENTRY_ID], limit=2)
    assert [r["audit_log_id"] for r in first["items"]] == ["audit_001", "audit_002"]
    assert first["next_token"] == "2"
    second = await audit.list_audit_log(
        runtime.service, objects=[ENTRY_ID], limit=2, cursor=first["next_token"]
    )
    assert [r["audit_log_id"] for r in second["items"]] == ["audit_003", "audit_005"]
    assert second["next_token"] is None
    row = first["items"][0]
    assert row["action"] == "Created"
    assert row["user_handle"] == "example"
    assert row["client_name"] == "Benchling"
    assert "__typename" not in row


async def test_list_without_object_reads_what_the_app_may_see(runtime, fake) -> None:
    load(fake)
    page = await audit.list_audit_log(runtime.service)
    assert "objectId.anyOf" not in fake.calls[-1].params
    assert len(page["items"]) == 5
    summary = page["summary"]
    assert summary["events"] == 5
    assert summary["first_event_at"] == "2026-06-11T12:00:00Z"
    assert summary["last_event_at"] == "2026-06-15T12:00:00Z"
    assert [u["user_id"] for u in summary["users"]] == ["ent_user1", "ent_user2"]
    assert summary["clients"] == [
        {"value": "Benchling", "count": 4},
        {"value": "Example App", "count": 1},
    ]


async def test_entry_display_id_is_resolved(runtime, fake) -> None:
    load(fake)
    page = await audit.list_audit_log(runtime.service, objects=["EXP-1"])
    assert page["objects"] == [
        {"input": "EXP-1", "object_id": ENTRY_ID, "resolved_by": "entry", "display_id": "EXP-1"}
    ]
    assert fake.calls[-1].params["objectId.anyOf"] == ENTRY_ID


async def test_result_id_is_sent_as_given(runtime, fake) -> None:
    load(fake)
    page = await audit.list_audit_log(runtime.service, objects=[RESULT_ID])
    assert page["objects"][0]["resolved_by"] == "as_given"
    assert [r["audit_log_id"] for r in page["items"]] == ["audit_004"]


async def test_duplicate_objects_are_sent_once(runtime, fake) -> None:
    load(fake)
    page = await audit.list_audit_log(runtime.service, objects=[ENTRY_ID, "EXP-1", RESULT_ID])
    assert [o["object_id"] for o in page["objects"]] == [ENTRY_ID, RESULT_ID]
    assert fake.calls[-1].params["objectId.anyOf"] == f"{ENTRY_ID},{RESULT_ID}"


async def test_get_one_record(runtime, fake) -> None:
    load(fake)
    got = await audit.get_audit_log(runtime.service, "audit_003")
    assert got["user_name"] == "Other User"
    assert got["client_name"] == "Example App"
    with pytest.raises(NotFoundError):
        await audit.get_audit_log(runtime.service, "audit_missing")
    with pytest.raises(ValidationError):
        await audit.get_audit_log(runtime.service, "bad/id")


async def test_access_denied_explains_possible_permission_need(runtime, fake) -> None:
    load(fake)
    fake.fail("GET", "/audit-log/items", 403)
    with pytest.raises(AccessError) as caught:
        await audit.list_audit_log(runtime.service, objects=[ENTRY_ID])
    assert "admin access" in caught.value.message


async def test_bad_filters_are_rejected_before_any_request(runtime, fake) -> None:
    load(fake)
    before = len(fake.calls)
    for kwargs in (
        {"objects": [f"etr_{n}" for n in range(11)]},
        {"objects": ["not an id!"]},
        {"objects": ["a,b"]},
        {"users": ["example"]},
        {"sort": "name"},
        {"created_after": "2026-06-15T12:00:00"},
        {"created_after": "2026-06-20", "created_before": "2026-06-10"},
        {"created_after": "yesterday"},
        {"limit": 0},
        {"cursor": ""},
        {"actions": ""},
    ):
        with pytest.raises(ValidationError):
            await audit.list_audit_log(runtime.service, **kwargs)
    assert not [c for c in fake.calls[before:] if "audit-log" in c.path]


async def test_export_writes_csv_history_and_summary(runtime, fake, tmp_path) -> None:
    load(fake)
    output = tmp_path / "history.csv"
    result = await audit.export_history(
        runtime.service, object_ref="EXP-1", path=str(output), file_format="csv"
    )
    assert result["event_count"] == 4
    assert result["source"]["object"]["object_id"] == ENTRY_ID
    assert result["summary"]["events"] == 4
    rows = list(csv.DictReader(output.open(encoding="utf-8")))
    assert [r["audit_log_id"] for r in rows] == [
        "audit_001",
        "audit_002",
        "audit_003",
        "audit_005",
    ]
    assert list(rows[0]) == audit.COLUMN_NAMES
    assert rows[0]["old_value"] == ""
    assert not [c for c in fake.calls if c.method != "GET" and c.path != "/oauth/token"]


async def test_export_json_keeps_summary_in_file(runtime, fake, tmp_path) -> None:
    load(fake)
    output = tmp_path / "history.json"
    result = await audit.export_history(
        runtime.service,
        object_ref=RESULT_ID,
        path=str(output),
        file_format="json",
        sort="created-desc",
    )
    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["kind"] == "audit-history"
    assert [e["audit_log_id"] for e in document["events"]] == ["audit_004"]
    assert document["summary"] == result["summary"]
    assert result["checksum_algorithm"] == "sha256"


async def test_export_refuses_overwrite_and_bad_options(runtime, fake, tmp_path) -> None:
    load(fake)
    output = tmp_path / "history.csv"
    output.write_text("keep", encoding="utf-8")
    with pytest.raises(ValidationError):
        await audit.export_history(runtime.service, object_ref=ENTRY_ID, path=str(output))
    assert output.read_text(encoding="utf-8") == "keep"
    await audit.export_history(
        runtime.service, object_ref=ENTRY_ID, path=str(output), overwrite=True
    )
    assert output.read_text(encoding="utf-8").startswith("created_at,")
    for kwargs in (
        {"file_format": "pdf"},
        {"overwrite": "yes"},
        {"max_events": 0},
        {"object_ref": [ENTRY_ID, RESULT_ID]},
        {"object_ref": []},
        {"path": str(tmp_path / "missing" / "x.csv")},
        {"path": ""},
    ):
        args = {"object_ref": ENTRY_ID, "path": str(tmp_path / "other.csv"), **kwargs}
        with pytest.raises(ValidationError):
            await audit.export_history(runtime.service, **args)
    assert not (tmp_path / "other.csv").exists()
    assert not list(tmp_path.glob(".*partial"))


async def test_export_over_max_events_writes_nothing(runtime, fake, tmp_path) -> None:
    load(fake)
    output = tmp_path / "history.csv"
    with pytest.raises(ValidationError) as caught:
        await audit.export_history(
            runtime.service, object_ref=ENTRY_ID, path=str(output), max_events=2
        )
    assert caught.value.details == {"max_events": 2}
    assert not output.exists()


async def test_export_pages_through_every_page(runtime, fake, tmp_path) -> None:
    fake.audit_log = [
        record(n % 20, id=f"audit_{n:04d}", createdAt=f"2026-06-11T12:{n // 60:02d}:{n % 60:02d}Z")
        for n in range(250)
    ]
    output = tmp_path / "history.csv"
    result = await audit.export_history(runtime.service, object_ref=ENTRY_ID, path=str(output))
    assert result["event_count"] == 250
    pages = [c for c in fake.calls if c.path.endswith("/audit-log/items")]
    assert len(pages) == 3


def test_cli_commands(benchling_env, fake, monkeypatch, tmp_path) -> None:
    load(fake)
    from conftest import runtime_for

    monkeypatch.setattr(cli.CliCall, "_open", lambda self: runtime_for(fake))
    code, payload = run(["audit", "list", "--object", ENTRY_ID, "--env", "sandbox"])
    assert code == 0 and payload["ok"] is True
    assert len(payload["data"]["items"]) == 4
    code, payload = run(["audit", "get", "audit_002", "--env", "sandbox"])
    assert code == 0 and payload["data"]["audit_log_id"] == "audit_002"
    output = tmp_path / "h.csv"
    code, payload = run(
        ["audit", "export", "--object", ENTRY_ID, "--output", str(output), "--env", "sandbox"]
    )
    assert code == 0 and payload["data"]["event_count"] == 4
    assert output.exists()
    code, payload = run(["audit", "list", "--sort", "name", "--env", "sandbox"])
    assert code != 0 and payload["error"]["code"] == "validation_error"


async def test_more_invalid_inputs(runtime, fake) -> None:
    load(fake)
    for objects in ([""], [3], ["a,b"]):  # a comma reaches resolve_object directly
        with pytest.raises(ValidationError):
            await audit.resolve_object(runtime.service, objects[0])
    with pytest.raises(ValidationError):
        await audit.list_audit_log(runtime.service, objects=3)
    with pytest.raises(ValidationError):
        await audit.list_audit_log(runtime.service, created_after="")
    with pytest.raises(ValidationError):
        await audit.resolve_objects(runtime.service, None, required=True)


async def test_malformed_responses_are_upstream_errors(runtime, fake) -> None:
    from benchling_tools.errors import UpstreamError

    load(fake)
    fake.payload_overrides.append(("/audit-log/items", 200, {"items": "nope"}))
    with pytest.raises(UpstreamError):
        await audit.list_audit_log(runtime.service)
    fake.payload_overrides.append(("/audit-log/items", 200, {"items": [], "nextToken": 5}))
    with pytest.raises(UpstreamError):
        await audit.list_audit_log(runtime.service)
    fake.payload_overrides.append(("/audit-log/audit_001", 200, {"no": "id"}))
    with pytest.raises(UpstreamError):
        await audit.get_audit_log(runtime.service, "audit_001")


async def test_get_and_export_access_denied_carry_the_note(runtime, fake, tmp_path) -> None:
    load(fake)
    fake.fail("GET", "/audit-log/audit_001", 403)
    with pytest.raises(AccessError, match="admin access"):
        await audit.get_audit_log(runtime.service, "audit_001")
    fake.fail("GET", "/audit-log/items", 403)
    with pytest.raises(AccessError, match="admin access"):
        await audit.export_history(
            runtime.service, object_ref=ENTRY_ID, path=str(tmp_path / "h.csv")
        )
    assert not (tmp_path / "h.csv").exists()


async def test_export_rejects_a_directory_and_a_list_of_one(runtime, fake, tmp_path) -> None:
    load(fake)
    with pytest.raises(ValidationError):
        await audit.export_history(runtime.service, object_ref=ENTRY_ID, path=str(tmp_path))
    result = await audit.export_history(
        runtime.service, object_ref=[ENTRY_ID], path=str(tmp_path / "one.csv")
    )
    assert result["event_count"] == 4


def test_csv_cells_render_every_type() -> None:
    assert audit._csv_cell(True) == "true"
    assert audit._csv_cell(3) == "3"
    assert audit._csv_cell(["b", "a"]) == '["b","a"]'
    assert audit._csv_cell(None) == ""


def test_summary_groups_missing_values() -> None:
    summary = audit.summarize(
        [
            {"client_name": None, "user_id": None},
            {"client_name": "Benchling", "user_id": "ent_a"},
        ]
    )
    assert sorted(summary["clients"], key=lambda c: str(c["value"])) == [
        {"value": "Benchling", "count": 1},
        {"value": None, "count": 1},
    ]
    assert summary["first_event_at"] is None


async def test_export_drops_a_record_repeated_across_pages(runtime, fake, tmp_path) -> None:
    load(fake)
    fake.audit_log.insert(2, dict(HISTORY[1]))
    result = await audit.export_history(
        runtime.service, object_ref=ENTRY_ID, path=str(tmp_path / "h.csv")
    )
    assert result["event_count"] == 4


async def test_time_range_compares_fractional_seconds_as_times(runtime, fake) -> None:
    load(fake)
    # Text order puts "...00.500Z" before "...00Z", but the time is later.
    with pytest.raises(ValidationError, match="later than"):
        await audit.list_audit_log(
            runtime.service,
            created_after="2026-06-15T12:00:00.500Z",
            created_before="2026-06-15T12:00:00Z",
        )
    page = await audit.list_audit_log(
        runtime.service,
        created_after="2026-06-15T12:00:00Z",
        created_before="2026-06-15T12:00:00.500Z",
    )
    assert page["filters"]["created_before"] == "2026-06-15T12:00:00.500000Z"


async def test_audit_timezone_offsets_empty_export_and_max_events_boundaries(
    runtime, fake, tmp_path
) -> None:
    from benchling_tools.errors import NotFoundError

    load(fake)
    # Non-UTC offset normalized to UTC and compared as equal instants
    page = await audit.list_audit_log(
        runtime.service,
        actions=["CREATE", "CREATE"],
        created_after="2026-06-15T07:00:00-05:00",
        created_before="2026-06-15T12:00:00Z",
    )
    assert page["filters"]["action"] == ["CREATE"]
    assert page["filters"]["created_after"] == "2026-06-15T12:00:00Z"
    assert page["filters"]["created_before"] == "2026-06-15T12:00:00Z"

    # Naive timestamp is rejected
    with pytest.raises(ValidationError, match="time zone"):
        await audit.list_audit_log(runtime.service, created_after="2026-06-15T12:00:00")

    # Empty audit log exports valid CSV header and empty JSON events list
    fake.audit_log = []
    empty_csv = tmp_path / "empty.csv"
    res_csv = await audit.export_history(
        runtime.service, object_ref=ENTRY_ID, path=str(empty_csv), file_format="csv"
    )
    assert res_csv["event_count"] == 0
    assert len(empty_csv.read_text(encoding="utf-8").splitlines()) == 1

    empty_json = tmp_path / "empty.json"
    res_json = await audit.export_history(
        runtime.service, object_ref=ENTRY_ID, path=str(empty_json), file_format="json"
    )
    assert res_json["event_count"] == 0
    assert json.loads(empty_json.read_text(encoding="utf-8"))["events"] == []

    # max_events boundary: exact match succeeds, one fewer fails and writes nothing
    load(fake)
    exact_path = tmp_path / "exact.csv"
    res_exact = await audit.export_history(
        runtime.service, object_ref=ENTRY_ID, path=str(exact_path), max_events=4
    )
    assert res_exact["event_count"] == 4
    over_path = tmp_path / "over.csv"
    with pytest.raises(ValidationError, match="max_events"):
        await audit.export_history(
            runtime.service, object_ref=ENTRY_ID, path=str(over_path), max_events=3
        )
    assert not over_path.exists()
    for bad_cap in (0, 1_000_001):
        with pytest.raises(ValidationError):
            await audit.export_history(
                runtime.service,
                object_ref=ENTRY_ID,
                path=str(tmp_path / "bad.csv"),
                max_events=bad_cap,
            )

    # 404 and 429 handling
    fake.fail("GET", "/audit-log/audit_missing", 404)
    with pytest.raises(NotFoundError):
        await audit.get_audit_log(runtime.service, "audit_missing")

    before_429 = len(fake.calls)
    fake.fail("GET", "/audit-log/items", 429)
    retried = await audit.list_audit_log(runtime.service)
    assert len(retried["items"]) == len(HISTORY)
    assert len(fake.calls) >= before_429 + 2


async def test_audit_uncovered_write_race_oserror_reraise_and_missing_id(
    runtime, fake, tmp_path, monkeypatch
) -> None:
    # _reraise passes through non-403 AccessError unchanged
    other_err = RuntimeError("other")
    assert audit._reraise(other_err) is other_err

    # _write FileExistsError race and OSError handling
    target = tmp_path / "race.csv"
    target.write_text("existing", encoding="utf-8")
    with pytest.raises(ValidationError, match="overwrite"):
        audit._write(target, b"new", overwrite=False)

    def _boom_link(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("os.link", _boom_link)
    with pytest.raises(ValidationError, match="Could not write audit export file"):
        audit._write(tmp_path / "oserr.csv", b"data", overwrite=False)
    monkeypatch.undo()

    # export_history handles records with missing/non-string auditLogId
    load(fake)
    fake.audit_log.append({**HISTORY[0], "id": None})
    out_path = tmp_path / "no_id.json"
    res = await audit.export_history(
        runtime.service, object_ref=ENTRY_ID, path=str(out_path), file_format="json"
    )
    assert res["event_count"] == 5


async def test_audit_summarize_counts_tiebreaks_and_csv_cell_booleans() -> None:
    events = [
        {
            "user_id": "ent_b",
            "user_handle": "beta",
            "user_name": "Beta User",
            "action": "Zebra",
            "item_type": "Result",
            "created_at": "2026-06-11T12:00:00Z",
        },
        {
            "user_id": "ent_a",
            "user_handle": "alpha",
            "user_name": "Alpha User",
            "action": "Alpha",
            "item_type": "Entry",
            "created_at": "2026-06-12T12:00:00Z",
        },
        {
            "user_id": "ent_a",
            "user_handle": "alpha",
            "user_name": "Alpha User",
            "action": "Alpha",
            "item_type": "Entry",
            "created_at": "2026-06-13T12:00:00Z",
        },
        {
            "user_id": "ent_c",
            "user_handle": "gamma",
            "user_name": "Gamma User",
            "action": "Beta",
            "item_type": "Result",
            "created_at": "2026-06-14T12:00:00Z",
        },
    ]
    summary = audit.summarize(events)
    assert summary["users"] == [
        {"user_id": "ent_a", "user_handle": "alpha", "user_name": "Alpha User", "count": 2},
        {"user_id": "ent_b", "user_handle": "beta", "user_name": "Beta User", "count": 1},
        {"user_id": "ent_c", "user_handle": "gamma", "user_name": "Gamma User", "count": 1},
    ]
    # Tie-breaking for actions with equal count (1): Beta before Zebra
    assert summary["actions"] == [
        {"value": "Alpha", "count": 2},
        {"value": "Beta", "count": 1},
        {"value": "Zebra", "count": 1},
    ]
    assert summary["items"] == [
        {"value": "Entry", "count": 2},
        {"value": "Result", "count": 2},
    ]
    assert audit._csv_cell(True) == "true"
    assert audit._csv_cell(False) == "false"


async def test_audit_export_forwards_filters_requires_object_and_checks_boundaries(
    runtime, fake, tmp_path, monkeypatch
) -> None:
    load(fake)
    # Missing object_ref must be rejected for export_history
    with pytest.raises(ValidationError):
        await audit.export_history(
            runtime.service, object_ref=None, path=str(tmp_path / "no_obj.csv")
        )

    # max_events rejects bool and accepts 1 and MAX_EVENTS_LIMIT
    for bad in (True, False):
        with pytest.raises(ValidationError):
            await audit.export_history(
                runtime.service,
                object_ref=ENTRY_ID,
                path=str(tmp_path / "bool.csv"),
                max_events=bad,
            )
    assert audit._max_events(1) == 1
    assert audit._max_events(audit.MAX_EVENTS_LIMIT) == audit.MAX_EVENTS_LIMIT
    # _values accepts exactly maximum items
    assert (
        len(
            audit._values(
                [f"a{i}" for i in range(audit.FILTER_LIMIT)], "action", audit.FILTER_LIMIT
            )
        )
        == audit.FILTER_LIMIT
    )

    # list_audit_log default limit=50, api_version=3, and rejects non-dict item in items
    listed = await audit.list_audit_log(runtime.service)
    assert listed["routing"]["api_version"] == 3
    assert fake.calls[-1].params["pageSize"] == "50"

    # export_history forwards sort, actions, users, reason_codes, created_after, created_before
    json_path = tmp_path / "filtered.json"
    res = await audit.export_history(
        runtime.service,
        object_ref=ENTRY_ID,
        path=str(json_path),
        file_format="json",
        sort="created-desc",
        actions=["Archived"],
        users=["ent_user1"],
        reason_codes=["cleanup"],
        created_after="2026-06-01",
        created_before="2026-06-30",
    )
    params = fake.calls[-1].params
    assert params["sort"] == "createdAt:desc"
    assert params["action.anyOf"] == "Archived"
    assert params["userId.anyOf"] == "ent_user1"
    assert params["reasonCode.anyOf"] == "cleanup"
    assert params["createdAt.gte"] == "2026-06-01T00:00:00Z"
    assert params["createdAt.lte"] == "2026-06-30T23:59:59Z"
    assert res["path"] == str(json_path)
    doc = json.loads(json_path.read_text(encoding="utf-8"))
    assert doc["source"]["api_version"] == 3
    assert doc["source"]["object"]["object_id"] == ENTRY_ID

    # CSV export uses LF line endings (no CRLF)
    csv_path = tmp_path / "lf.csv"
    await audit.export_history(runtime.service, object_ref=ENTRY_ID, path=str(csv_path))
    raw_bytes = csv_path.read_bytes()
    assert b"\r\n" not in raw_bytes
    assert b"\n" in raw_bytes

    # Non-dict item in audit-log items raises UpstreamError
    from benchling_tools.errors import UpstreamError

    async def bad_request(*args, **kwargs):
        return {"items": ["not-a-dict"]}

    monkeypatch.setattr(runtime.service.api, "request", bad_request)
    with pytest.raises(UpstreamError):
        await audit.list_audit_log(runtime.service)


def _outcome(body: dict[str, Any] | None, key: str) -> tuple[bool, Any]:
    if body is None or not body["ok"]:
        return False, None
    data = body["data"]
    return True, len(data["items"]) if key == "items" else data[key]


async def _mcp_call(fake, tool: str, arguments: dict[str, Any]):
    from conftest import runtime_for
    from mcp.shared.memory import create_connected_server_and_client_session as Client

    from benchling_tools.mcp_server import build_mcp_server
    from benchling_tools.runtime import RuntimePool

    pool = RuntimePool(runtimes={"sandbox": runtime_for(fake)})
    async with Client(build_mcp_server(pool)._mcp_server) as client:
        reply = await client.call_tool(tool, {"env": "sandbox", **arguments})
    await pool.close()
    return reply.structuredContent


_INTEGER_CASES = [
    ("2", 2),
    ("1_0", "1_0"),
    ("+2", "+2"),
    ("true", True),
    ("2.0", 2.0),
    ("2.0", "2.0"),
    ("0", 0),
]


@pytest.mark.parametrize(("cli_text", "mcp_value"), _INTEGER_CASES)
async def test_mcp_audit_list_limit_accepts_what_the_cli_accepts(
    benchling_env, fake, monkeypatch, cli_text: str, mcp_value: object
) -> None:
    from conftest import runtime_for

    load(fake)
    monkeypatch.setattr(cli.CliCall, "_open", lambda self: runtime_for(fake))
    # The CLI starts its own event loop, so it runs outside this test's loop.
    _, printed = await asyncio.to_thread(
        run, ["audit", "list", "--object", ENTRY_ID, "--limit", cli_text, "--env", "sandbox"]
    )
    replied = await _mcp_call(fake, "audit_list", {"object": [ENTRY_ID], "limit": mcp_value})
    assert _outcome(replied, "items") == _outcome(printed, "items")
    assert fake.writes() == []


@pytest.mark.parametrize(
    ("cli_text", "mcp_value"),
    [*_INTEGER_CASES, ("5", 5), ("5.0", 5.0), ("5.0", "5.0"), ("1000001", 1000001)],
)
async def test_mcp_audit_export_max_events_accepts_what_the_cli_accepts(
    benchling_env, fake, monkeypatch, tmp_path, cli_text: str, mcp_value: object
) -> None:
    from conftest import runtime_for

    load(fake)
    monkeypatch.setattr(cli.CliCall, "_open", lambda self: runtime_for(fake))
    cli_path = tmp_path / "cli.csv"
    mcp_path = tmp_path / "mcp.csv"
    _, printed = await asyncio.to_thread(
        run,
        [
            "audit",
            "export",
            "--object",
            ENTRY_ID,
            "--output",
            str(cli_path),
            "--max-events",
            cli_text,
            "--env",
            "sandbox",
        ],
    )
    replied = await _mcp_call(
        fake,
        "audit_export",
        {"object": ENTRY_ID, "output": str(mcp_path), "max_events": mcp_value},
    )
    assert _outcome(replied, "event_count") == _outcome(printed, "event_count")
    assert cli_path.exists() == mcp_path.exists()
    assert fake.writes() == []


def _serve_audit_pages(runtime, pages: list) -> None:
    """Answer V3 GET /audit-log/items with ``pages`` in order (the last one repeats)."""
    original = runtime.service.api.request
    state = {"n": 0}

    async def wrapped(method, path, **kwargs):
        if path == "/audit-log/items":
            index = min(state["n"], len(pages) - 1)
            state["n"] += 1
            return pages[index]
        return await original(method, path, **kwargs)

    runtime.service.api.request = wrapped


async def test_list_falsey_non_string_next_token_is_upstream_error(runtime, fake) -> None:
    from benchling_tools.errors import UpstreamError

    load(fake)
    for bad in (0, False):
        _serve_audit_pages(runtime, [{"items": HISTORY[:2], "nextToken": bad}])
        with pytest.raises(UpstreamError, match="pagination token that is not a string"):
            await audit.list_audit_log(runtime.service, objects=[ENTRY_ID], limit=2)
    _serve_audit_pages(runtime, [{"items": HISTORY[:2], "nextToken": ""}])
    page = await audit.list_audit_log(runtime.service, objects=[ENTRY_ID], limit=2)
    assert page["next_token"] is None


async def test_export_non_string_next_token_writes_nothing(runtime, fake, tmp_path) -> None:
    from benchling_tools.errors import UpstreamError

    load(fake)
    for bad in (0, False, ["a"]):
        _serve_audit_pages(
            runtime,
            [
                {"items": HISTORY[:2], "nextToken": bad},
                {"items": HISTORY[2:], "nextToken": None},
            ],
        )
        path = tmp_path / "history.csv"
        with pytest.raises(UpstreamError, match="pagination token that is not a string"):
            await audit.export_history(
                runtime.service, object_ref=ENTRY_ID, path=str(path), file_format="csv"
            )
        assert not path.exists()


async def test_export_follows_pages_and_stops_on_repeated_token(runtime, fake, tmp_path) -> None:
    from benchling_tools.errors import UpstreamError

    load(fake)
    entries = [r for r in HISTORY if r["itemId"] == ENTRY_ID]
    _serve_audit_pages(
        runtime,
        [
            {"items": entries[:1], "nextToken": "p2"},
            {"items": entries[1:], "nextToken": None},
        ],
    )
    out = await audit.export_history(
        runtime.service, object_ref=ENTRY_ID, path=str(tmp_path / "ok.csv"), file_format="csv"
    )
    assert out["event_count"] == len(entries)
    _serve_audit_pages(runtime, [{"items": entries[:1], "nextToken": "p2"}])
    with pytest.raises(UpstreamError, match="repeated pagination token"):
        await audit.export_history(
            runtime.service,
            object_ref=ENTRY_ID,
            path=str(tmp_path / "loop.csv"),
            file_format="csv",
        )
    assert not (tmp_path / "loop.csv").exists()


async def test_export_stops_on_an_empty_next_token(runtime, fake, tmp_path) -> None:
    load(fake)
    entries = [r for r in HISTORY if r["itemId"] == ENTRY_ID]
    _serve_audit_pages(runtime, [{"items": entries, "nextToken": ""}])
    path = tmp_path / "empty-token.csv"
    out = await audit.export_history(
        runtime.service, object_ref=ENTRY_ID, path=str(path), file_format="csv"
    )
    assert out["event_count"] == len(entries)
    assert path.exists()


async def test_mcp_audit_integer_schemas_say_integer(benchling_env, fake) -> None:
    from conftest import runtime_for

    from benchling_tools.mcp_server import build_mcp_server
    from benchling_tools.runtime import RuntimePool

    pool = RuntimePool(runtimes={"sandbox": runtime_for(fake)})
    tools = {tool.name: tool for tool in await build_mcp_server(pool).list_tools()}
    await pool.close()
    for tool, param in (("audit_list", "limit"), ("audit_export", "max_events")):
        if tool not in tools:
            continue
        assert tools[tool].inputSchema["properties"][param]["type"] == "integer", tool
    assert "audit_list" in tools
