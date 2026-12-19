"""Pagination, truncation signals, and early-stop result fetching for entry_get full=True."""

from __future__ import annotations

from conftest import call
from fake_benchling import ENTRY_ID, TABLE_PART, TEXT_PART, text_part


def _linked_result(idx: int) -> dict[str, object]:
    return {
        "id": f"result_{idx}",
        "entry": {"id": ENTRY_ID},
        "fields": {"ct": {"value": idx}},
    }


async def test_entry_get_full_early_stops_linked_results_and_flags_truncation(client, fake) -> None:
    fake.results = [_linked_result(idx) for idx in range(1, 251)]
    fake.results_page_size = 100
    fake.parts = [text_part(TEXT_PART, "hello")]
    fake.calls.clear()

    data = (await call(client, "entry_get", reference=ENTRY_ID, full=True, result_limit=100))[
        "data"
    ]

    result_calls = [c for c in fake.calls if c.path.endswith("/result/items")]
    assert len(result_calls) == 1
    assert len(data["results"]) == 100
    assert data["completeness"] == "complete"
    assert data["page_complete"] is False
    assert data["truncated"] == {"parts": False, "results": True, "table_rows": []}
    assert data["pagination"]["results"] == {
        "offset": 0,
        "returned": 100,
        "total": None,
        "total_known": False,
        "next_offset": 100,
    }
    assert any("result_offset=100" in w and "results_list/export" in w for w in data["warnings"])


async def test_entry_get_full_reports_page_complete_when_everything_fits(client, fake) -> None:
    fake.parts = [text_part(TEXT_PART, "hello")]
    data = (
        await call(
            client,
            "entry_get",
            reference=ENTRY_ID,
            full=True,
            part_limit=100,
            result_limit=100,
            table_row_limit=250,
        )
    )["data"]

    assert data["completeness"] == "complete"
    assert data["page_complete"] is True
    assert data["truncated"] == {"parts": False, "results": False, "table_rows": []}
    assert data["warnings"] == []
    assert data["pagination"]["results"] == {
        "offset": 0,
        "returned": 3,
        "total": 3,
        "total_known": True,
        "next_offset": None,
    }


async def test_entry_get_full_reports_known_total_when_truncated_within_single_page(
    client, fake
) -> None:
    fake.results = [_linked_result(idx) for idx in range(1, 6)]
    fake.results_page_size = 100
    fake.parts = [text_part(TEXT_PART, "hello")]

    data = (await call(client, "entry_get", reference=ENTRY_ID, full=True, result_limit=2))["data"]

    assert data["page_complete"] is False
    assert data["truncated"] == {"parts": False, "results": True, "table_rows": []}
    assert data["pagination"]["results"] == {
        "offset": 0,
        "returned": 2,
        "total": 5,
        "total_known": True,
        "next_offset": 2,
    }
    assert any("Returned 2 of 5 results" in w for w in data["warnings"])


async def test_entry_get_full_flags_truncated_table_rows_and_parts(client, fake) -> None:
    data = (
        await call(
            client,
            "entry_get",
            reference=ENTRY_ID,
            full=True,
            part_limit=4,
            result_limit=100,
            table_row_limit=1,
        )
    )["data"]

    assert data["page_complete"] is False
    assert data["truncated"]["parts"] is True
    assert data["truncated"]["results"] is False
    assert data["truncated"]["table_rows"] == [TABLE_PART]
    assert any("part_offset=4" in w for w in data["warnings"])
    assert any(TABLE_PART in w for w in data["warnings"])


async def test_entry_get_full_include_results_false_skips_results_walk(client, fake) -> None:
    fake.parts = [text_part(TEXT_PART, "hello")]
    fake.calls.clear()

    data = (
        await call(
            client,
            "entry_get",
            reference=ENTRY_ID,
            full=True,
            include_results=False,
        )
    )["data"]

    assert not any(c.path.endswith("/result/items") for c in fake.calls)
    assert data["results"] == []
    assert data["result_retrieval"]["skipped"] is True
    assert data["page_complete"] is True
    assert data["truncated"] == {"parts": False, "results": False, "table_rows": []}
    assert data["pagination"]["results"] == {
        "offset": 0,
        "returned": 0,
        "total": None,
        "total_known": False,
        "next_offset": None,
        "skipped": True,
    }


async def test_entry_get_full_distinguishes_retrieval_errors_from_paging(client, fake) -> None:
    fake.fail("GET", "/api/v3/result/items", 403, times=50)
    fake.parts = [text_part(TEXT_PART, "hello")]

    data = (await call(client, "entry_get", reference=ENTRY_ID, full=True))["data"]

    assert data["completeness"] == "partial"
    assert any(issue["reason"] == "linked_results_unavailable" for issue in data["issues"])
    assert data["page_complete"] is True
    assert data["truncated"] == {"parts": False, "results": False, "table_rows": []}
