"""FastMCP server exposing the NOMIS (ONS labour market) API.

Six tools shaped around the discovery chain the API actually requires:
search datasets, read the dimensions of one, look up dimension codes, then
fetch data. Codes are opaque integers that cannot be guessed, so the fetch
tools document that they must come from ``search_codes``.

Nothing here writes to stdout; the stdio transport owns it.
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from .client import ANONYMOUS_CELL_LIMIT, NomisClient, NomisError
from .parse import parse_codelist, parse_data_csv, parse_dataset_search, parse_overview

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
# httpx logs each request URL at INFO, and the URL carries the uid.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("nomis_mcp")

MAX_RECORD_LIMIT = 5_000
DEFAULT_RECORD_LIMIT = 200
DEFAULT_SELECT = "date_name,geography_name,geography_code,obs_value,record_count"
MAX_SEARCH_RESULTS = 40

mcp = FastMCP("nomis")
client = NomisClient()


def _output_dir() -> Path:
    return Path(os.environ.get("NOMIS_OUTPUT_DIR", "~/nomis-downloads")).expanduser()


def _wildcard(pattern: str) -> str:
    """NOMIS search matches nothing without wildcards; add them if absent."""
    pattern = pattern.strip()
    if not pattern:
        return "*"
    if "*" not in pattern:
        return f"*{pattern}*"
    return pattern


@mcp.tool
async def check_auth() -> dict[str, Any]:
    """Report whether the server holds a NOMIS API key, and test the cell limit.

    Without a key, every data request is silently capped at 25,000 records:
    NOMIS answers with HTTP 200 and a truncated body, no error. With a valid
    unique ID the cap is lifted.

    Run this when a fetch reports truncation, or to confirm setup. The probe
    downloads one narrow column of a large query, so it takes a few seconds.

    To obtain a key: sign in at nomisweb.co.uk, open My Account, and copy the
    unique ID (it starts with ``0x``). Supply it to this server as the
    ``NOMIS_UID`` environment variable, or point ``NOMIS_CONFIG_FILE`` at a
    YAML file with ``nomis: {uid: 0x...}``. The key is a password: it is never
    exposed as a tool parameter and is redacted from every URL returned here.
    """
    result: dict[str, Any] = {
        "key_configured": client.authenticated,
        "key_source": (
            "NOMIS_UID environment variable"
            if os.environ.get("NOMIS_UID")
            else "NOMIS_CONFIG_FILE"
            if client.authenticated
            else None
        ),
        "anonymous_cell_limit": ANONYMOUS_CELL_LIMIT,
    }
    try:
        result.update(await client.probe_cell_limit())
    except NomisError as exc:
        result["probe_error"] = str(exc)

    if not client.authenticated:
        result["advice"] = (
            "No key configured. Queries are capped at 25,000 records and will "
            "be truncated without warning. Set NOMIS_UID to lift the cap."
        )
    elif result.get("cell_limit_lifted") is False:
        result["advice"] = (
            "A key is configured but the cap is still applied, so the key is "
            "probably invalid or expired. Check it in My Account on nomisweb.co.uk."
        )
    return result


@mcp.tool
async def search_datasets(
    query: Annotated[
        str,
        "Search term, e.g. 'claimant' or 'travel to work'. Prefix with a field "
        "to target it: 'name-*claimant*', 'description-*earnings*', "
        "'keywords-*employment*', 'contenttype-*census*', 'units-*persons*'. "
        "A bare term searches names and descriptions.",
    ],
) -> dict[str, Any]:
    """Find NOMIS datasets by keyword. Start here, then call get_dataset_dimensions.

    Returns dataset ids such as NM_1_1 along with name, description, keywords
    and status. Prefer datasets whose status is "Current (being actively
    updated)" over "Historical (not actively being updated)" unless the user
    asked for a historical series.

    NOMIS publishes over 1,600 datasets, so a narrow term is better than a
    broad one. Census topic summary tables are named with a TS prefix, e.g.
    searching 'TS058' finds the travel-to-work table.
    """
    term = query.strip()
    if "-" in term.split("*")[0] and term.split("-")[0] in {
        "name",
        "description",
        "keywords",
        "contenttype",
        "units",
    }:
        field, _, rest = term.partition("-")
        search = f"{field}-{_wildcard(rest)}"
    else:
        search = _wildcard(term)

    payload = await client.get_json("dataset/def.sdmx.json", {"search": search})
    datasets = parse_dataset_search(payload)
    shown = datasets[:MAX_SEARCH_RESULTS]

    return {
        "search": search,
        "matched": len(datasets),
        "returned": len(shown),
        "truncated": len(datasets) > len(shown),
        "datasets": shown,
    }


@mcp.tool
async def get_dataset_dimensions(
    dataset_id: Annotated[str, "Dataset id from search_datasets, e.g. NM_1_1"],
) -> dict[str, Any]:
    """List the dimensions a dataset accepts as filters, and its geography types.

    Essential before fetching. Dimensions vary per dataset: across NOMIS there
    are over 480 distinct dimension concepts, and only 'measures', 'freq' and
    'geography' are near-universal. A filter this tool does not list will be
    rejected or silently ignored by fetch_data.

    The returned 'geography_types' are the vintages available for this dataset,
    e.g. TYPE424 (local authorities as of April 2023) or TYPE151 (2021 LSOAs).
    Pick one, then pass it to search_codes to resolve an area name to a code.
    """
    payload = await client.get_json(f"dataset/{dataset_id.strip()}.overview.json")
    overview = parse_overview(payload)
    # NOMIS answers an unknown dataset with HTTP 200 and the id echoed back,
    # so presence of an id proves nothing. A real dataset always has a name.
    if not overview.get("name"):
        raise ToolError(
            f"No dataset '{dataset_id}'. NOMIS echoes unknown ids back rather "
            f"than erroring. Ids look like NM_1_1; use search_datasets."
        )
    overview["next_step"] = (
        "Resolve codes for each dimension you want to filter with search_codes, "
        "then call fetch_data."
    )
    return overview


@mcp.tool
async def search_codes(
    dataset_id: Annotated[str, "Dataset id, e.g. NM_1_1"],
    concept: Annotated[
        str,
        "Dimension name exactly as listed by get_dataset_dimensions, "
        "e.g. 'geography', 'sex', 'item', 'c2021_sexor_6'.",
    ],
    pattern: Annotated[
        str,
        "Text to match, case-insensitive, e.g. 'bristol'. Wildcards are added "
        "automatically. Use '*' to list everything.",
    ] = "*",
    type_code: Annotated[
        str | None,
        "Geography type such as 'TYPE424'. Required to search geography areas. "
        "Omit to list the available geography types first.",
    ] = None,
) -> dict[str, Any]:
    """Resolve dimension values to the numeric codes fetch_data needs.

    Codes are opaque integers (Bristol, City of is 1778384919 in TYPE424) and
    cannot be guessed or derived from ONS GSS codes. Always come here first.

    Geography needs two steps. Searching geography without a type_code returns
    the list of geography types for the dataset, because the top of the
    geography codelist holds only a handful of country nodes and a search there
    matches nothing and returns success. Pick a type, then search within it:

        search_codes('NM_1_1', 'geography')                     -> type list
        search_codes('NM_1_1', 'geography', 'bristol', 'TYPE424')
            -> value 1778384919, geog_code E06000023

    Non-geography dimensions are searched directly, no type_code needed.
    """
    dataset_id = dataset_id.strip()
    concept = concept.strip().lower()

    if concept == "geography" and not type_code:
        payload = await client.get_json(f"dataset/{dataset_id}.overview.json")
        types = parse_overview(payload).get("geography_types", [])
        needle = pattern.strip().strip("*").lower()
        if needle:
            types = [t for t in types if needle in str(t.get("name", "")).lower()]
        return {
            "step": "geography types",
            "note": (
                "These are geography vintages, not areas. Call search_codes "
                "again with one of these as type_code to find an area code."
            ),
            "count": len(types),
            "geography_types": types,
        }

    path = (
        f"dataset/{dataset_id}/geography/{type_code}.def.sdmx.json"
        if concept == "geography"
        else f"dataset/{dataset_id}/{concept}.def.sdmx.json"
    )
    payload = await client.get_json(path, {"search": _wildcard(pattern)})
    codes = parse_codelist(payload)

    if not codes:
        hint = (
            f"No {concept} codes match '{pattern}'"
            + (f" in {type_code}" if type_code else "")
            + ". Check the dimension name with get_dataset_dimensions, or widen "
            "the pattern to '*'."
        )
        return {"count": 0, "codes": [], "hint": hint}

    return {"count": len(codes), "codes": codes[:200]}


@mcp.tool
async def fetch_data(
    dataset_id: Annotated[str, "Dataset id, e.g. NM_1_1"],
    filters: Annotated[
        dict[str, str],
        "Dimension filters, keyed by the concept names from "
        "get_dataset_dimensions, with values from search_codes. Comma-separate "
        "multiple codes. Examples: {'geography': '1778384919', 'sex': '7', "
        "'item': '1', 'measures': '20100', 'time': 'latest'}. "
        "geography also accepts a range '1774190614...1774190617', a whole type "
        "'TYPE424', 'POSTCODE|bs1 5tr;424', 'LATLONG|51.45;-2.58;424', or "
        "'MAKE|my area|2013265921;2013265922'. time accepts 'latest', "
        "'latestMINUS12', 'previous', 'prevyear', 'first', or a date '2026-07'.",
    ],
    select: Annotated[
        list[str] | None,
        "Columns to return. Defaults to date, geography name and code, and "
        "value. Fewer columns means a smaller result.",
    ] = None,
    record_limit: Annotated[
        int, Field(ge=1, le=MAX_RECORD_LIMIT, description="Maximum rows to return")
    ] = DEFAULT_RECORD_LIMIT,
    record_offset: Annotated[int, Field(ge=0, description="Rows to skip")] = 0,
) -> dict[str, Any]:
    """Fetch observations from a dataset. Codes must come from search_codes.

    Returns rows plus 'total', the number of records matching the query, and
    'truncated'. Read them. NOMIS answers an oversized query with HTTP 200 and
    a body cut short with no error, so a result can look complete while holding
    a small fraction of the data. Never total, average or rank a truncated
    result; narrow the filters, or use fetch_data_to_file.

    A worked example, claimant count for Bristol in the latest month:

        fetch_data('NM_1_1', {'geography': '1778384919', 'sex': '7',
                              'item': '1', 'measures': '20100',
                              'time': 'latest'})

    Requesting a whole geography type (e.g. 'TYPE151' for 2021 LSOAs) across
    several dimensions produces millions of records. Use fetch_data_to_file.
    """
    dataset_id = dataset_id.strip()
    columns = list(select) if select else DEFAULT_SELECT.split(",")
    lowered = {c.lower() for c in columns}
    for required in ("record_count", "record_offset"):
        if required not in lowered:
            columns.append(required)

    params: dict[str, Any] = {k: v for k, v in filters.items() if v not in (None, "")}
    params.update(
        {
            "select": ",".join(columns),
            "RecordLimit": record_limit,
            "RecordOffset": record_offset,
        }
    )

    text, url = await client.get_csv(f"dataset/{dataset_id}.data.csv", params)
    if not text.strip():
        # A rejected query returns HTTP 200 with an empty body. A query that
        # simply matches nothing still returns a header row, so an empty body
        # means a filter name or the dataset id was wrong.
        raise ToolError(
            f"NOMIS rejected this query and returned an empty response, which "
            f"means a key in 'filters' is not a dimension of {dataset_id}, or "
            f"the dataset id is wrong. Call get_dataset_dimensions('{dataset_id}') "
            f"and use exactly the concept names it lists. URL: {url}"
        )
    if not text.lstrip().startswith('"') and "<" in text[:200]:
        raise ToolError(
            f"NOMIS did not return CSV. Check the dimension names in 'filters' "
            f"against get_dataset_dimensions. URL: {url}"
        )

    result = parse_data_csv(text)
    result["query_url"] = url
    result["dataset_id"] = dataset_id

    total = result.get("total")
    if result["returned"] == 0:
        result["hint"] = (
            "No records matched. Verify each code with search_codes; a code "
            "valid in one dataset is not valid in another."
        )
    elif result["truncated"]:
        capped_anonymously = (
            not client.authenticated
            and result["returned"] + record_offset >= ANONYMOUS_CELL_LIMIT
        )
        result["warning"] = (
            f"PARTIAL RESULT: {result['returned']} of {total} matching records. "
            + (
                "The 25,000-record anonymous cap was hit; run check_auth, an API "
                "key lifts it. "
                if capped_anonymously
                else f"Continue with record_offset={result['next_offset']}, "
                "narrow the filters, or use fetch_data_to_file. "
            )
            + "Do not aggregate or rank these rows as if they were complete."
        )
    return result


@mcp.tool
async def fetch_data_to_file(
    dataset_id: Annotated[str, "Dataset id, e.g. NM_1_1"],
    filters: Annotated[dict[str, str], "Same as fetch_data. Codes from search_codes."],
    filename: Annotated[
        str,
        "Output filename, e.g. 'lsoa_claimants.csv'. Written to the "
        "server's download directory.",
    ],
    select: Annotated[list[str] | None, "Columns to include. Default: all."] = None,
) -> dict[str, Any]:
    """Stream an unrestricted query to a CSV file instead of into the reply.

    For results too large to read: whole geography types, long time series,
    LSOA-level census tables. Nothing is loaded into memory or context, so use
    this rather than paging fetch_data hundreds of times.

    Without an API key the file is still capped at 25,000 records; run
    check_auth first if the row count looks suspiciously round.

    Returns the path for onward analysis in R, DuckDB or pandas.
    """
    safe_name = Path(filename.strip()).name
    if not safe_name:
        raise ToolError("filename must not be empty")
    if not safe_name.lower().endswith((".csv", ".tsv")):
        safe_name += ".csv"

    destination = _output_dir() / safe_name
    params: dict[str, Any] = {k: v for k, v in filters.items() if v not in (None, "")}
    if select:
        params["select"] = ",".join(select)

    written, rows = await client.download_csv(
        f"dataset/{dataset_id.strip()}.data.csv", params, destination
    )

    result: dict[str, Any] = {
        "path": str(destination),
        "bytes": written,
        "rows": rows,
        "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if not client.authenticated and rows >= ANONYMOUS_CELL_LIMIT:
        result["warning"] = (
            f"Exactly {rows} rows: this is the anonymous cap, so the file is "
            "almost certainly incomplete. Run check_auth."
        )
    return result


def main() -> None:
    logger.info(
        "nomis-mcp starting, api key %s",
        "configured" if client.authenticated else "NOT configured (25,000 cell cap)",
    )
    mcp.run()


if __name__ == "__main__":
    main()
