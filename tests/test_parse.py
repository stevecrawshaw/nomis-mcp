"""Parser tests against fixtures captured from the live API on 2026-08-29."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nomis_mcp.parse import (
    parse_codelist,
    parse_data_csv,
    parse_dataset_search,
    parse_overview,
)

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_parse_dataset_search_flattens_annotations() -> None:
    results = parse_dataset_search(load_json("search_claimant.json"))
    assert len(results) == 27
    nm_2_1 = next(r for r in results if r["id"] == "NM_2_1")
    assert nm_2_1["name"] == "claimant count - age and duration"
    assert nm_2_1["status"] == "Historical (not actively being updated)"
    assert "Claimants" in nm_2_1["keywords"]
    assert {"Current (being actively updated)"} & {r["status"] for r in results}


def test_parse_overview_returns_dimensions_and_geography_types() -> None:
    overview = parse_overview(load_json("overview_nm_1_1.json"))
    assert overview["id"] == "NM_1_1"
    concepts = {d["concept"] for d in overview["dimensions"]}
    assert {"geography", "time", "sex", "item", "measures"} <= concepts
    types = {t["type_code"] for t in overview["geography_types"]}
    assert "TYPE424" in types
    assert len(overview["geography_types"]) > 100


def test_parse_codelist_extracts_opaque_code_and_gss_code() -> None:
    codes = parse_codelist(load_json("codelist_bristol.json"))
    assert len(codes) == 1
    bristol = codes[0]
    assert bristol["value"] == 1778384919
    assert bristol["description"] == "Bristol, City of"
    assert bristol["geog_code"] == "E06000023"
    assert bristol["type_code"] == 424


def test_parse_codelist_empty_when_searched_above_a_geography_type() -> None:
    """Searching geography without a type returns success and no codes.

    This is the trap search_codes exists to route around.
    """
    assert parse_codelist(load_json("codelist_empty.json")) == []


def test_parse_data_csv_complete_result_is_not_truncated() -> None:
    result = parse_data_csv(load_text("data_small.csv"))
    assert result["returned"] == 1
    assert result["total"] == 1
    assert result["truncated"] is False
    assert result["rows"][0]["OBS_VALUE"] == "626"
    assert result["rows"][0]["GEOGRAPHY_CODE"] == "E06000023"


def test_parse_data_csv_detects_silent_truncation() -> None:
    """The failure mode that matters: HTTP 200, no error, partial body."""
    result = parse_data_csv(load_text("data_truncated.csv"))
    assert result["returned"] == 5
    assert result["total"] == 856128
    assert result["truncated"] is True
    assert result["next_offset"] == 5


def test_parse_data_csv_strips_bookkeeping_columns() -> None:
    result = parse_data_csv(load_text("data_small.csv"))
    assert "RECORD_COUNT" not in result["rows"][0]
    assert "RECORD_OFFSET" not in result["rows"][0]


def test_parse_data_csv_handles_empty_body() -> None:
    result = parse_data_csv("")
    assert result == {
        "rows": [],
        "returned": 0,
        "total": None,
        "truncated": False,
        "next_offset": 0,
    }


@pytest.mark.parametrize("name", ["codelist_bristol.json", "codelist_empty.json"])
def test_parse_codelist_never_raises_on_real_payloads(name: str) -> None:
    assert isinstance(parse_codelist(load_json(name)), list)
