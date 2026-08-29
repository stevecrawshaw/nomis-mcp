"""Parsers for NOMIS SDMX-JSON and CSV responses.

Pure functions, no network access, so they can be unit tested against saved
fixtures. NOMIS buries most useful metadata in ``annotations.annotation``
arrays keyed by ``annotationtitle``; these helpers flatten that into plain
dicts and drop everything an LLM does not need.
"""

from __future__ import annotations

import csv
import io
from typing import Any

# Columns returned by .data.csv that add nothing for an LLM reading a result.
_NOISE_SUFFIXES = ("_SORTORDER", "_TYPECODE", "URN")


def _annotations(node: dict[str, Any]) -> dict[str, Any]:
    """Flatten an SDMX ``annotations`` block into ``{title: text}``."""
    block = node.get("annotations") or {}
    items = block.get("annotation") or []
    if isinstance(items, dict):
        items = [items]
    return {
        str(a.get("annotationtitle")): a.get("annotationtext")
        for a in items
        if a.get("annotationtitle") is not None
    }


def _as_list(value: Any) -> list[Any]:
    """NOMIS collapses single-element arrays to objects; normalise that."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def parse_dataset_search(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten ``/dataset/def.sdmx.json`` into one dict per dataset."""
    families = _as_list(
        payload.get("structure", {}).get("keyfamilies", {}).get("keyfamily")
    )
    results: list[dict[str, Any]] = []
    for family in families:
        ann = _annotations(family)
        results.append(
            {
                "id": family.get("id"),
                "name": (family.get("name") or {}).get("value"),
                "description": (family.get("description") or {}).get("value"),
                "keywords": ann.get("Keywords"),
                "status": ann.get("Status"),
                "last_updated": ann.get("LastUpdated"),
            }
        )
    return results


def parse_overview(payload: dict[str, Any]) -> dict[str, Any]:
    """Flatten ``/dataset/{id}.overview.json`` into a compact summary.

    The overview embeds the geography type list, so this is the only call
    needed to learn both which dimensions a dataset accepts and which
    geography types are available for it.
    """
    ov = payload.get("overview") or {}
    dimensions: list[dict[str, Any]] = []
    geography_types: list[dict[str, Any]] = []

    for dim in _as_list((ov.get("dimensions") or {}).get("dimension")):
        concept = dim.get("concept")
        dimensions.append(
            {
                "concept": concept,
                "name": dim.get("name"),
                "codelist_size": dim.get("size"),
            }
        )
        if concept == "geography":
            for t in _as_list((dim.get("types") or {}).get("type")):
                geography_types.append(
                    {"type_code": t.get("value"), "name": t.get("name")}
                )

    units = (ov.get("units") or {}).get("unit") or {}
    if isinstance(units, list):
        units = units[0] if units else {}

    return {
        "id": ov.get("id"),
        "name": ov.get("name"),
        "description": ov.get("description"),
        "status": ov.get("status"),
        "coverage": ov.get("coverage"),
        "units": units.get("name"),
        "keywords": ov.get("keywords"),
        "last_updated": ov.get("lastupdated"),
        "dimensions": dimensions,
        "geography_types": geography_types,
    }


def parse_codelist(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten ``*.def.sdmx.json`` codelist responses into code dicts.

    Returns an empty list when the codelist carries no codes. For geography
    that means the search was run at the top of the hierarchy, where only a
    few country nodes live, rather than inside a geography type.
    """
    codelists = _as_list(
        payload.get("structure", {}).get("codelists", {}).get("codelist")
    )
    codes: list[dict[str, Any]] = []
    for codelist in codelists:
        for code in _as_list(codelist.get("code")):
            ann = _annotations(code)
            entry = {
                "value": code.get("value"),
                "description": (code.get("description") or {}).get("value"),
                "geog_code": ann.get("GeogCode"),
                "type_name": ann.get("TypeName"),
                "type_code": ann.get("TypeCode"),
                "parent_code": code.get("parentcode"),
            }
            codes.append({k: v for k, v in entry.items() if v is not None})
    return codes


def parse_data_csv(text: str, drop_noise: bool = True) -> dict[str, Any]:
    """Parse a ``.data.csv`` body and detect silent truncation.

    NOMIS answers an oversized query with HTTP 200 and a body cut to the cell
    limit, with no error of any kind. Every row carries ``RECORD_COUNT``, the
    true number of matching records, so comparing it against the rows actually
    returned is the only way to know the result is partial.

    Returns rows plus ``total``, ``returned`` and ``truncated``.
    """
    reader = csv.DictReader(io.StringIO(text))
    rows = [dict(r) for r in reader]

    total: int | None = None
    if rows and rows[0].get("RECORD_COUNT") not in (None, ""):
        try:
            total = int(rows[0]["RECORD_COUNT"])
        except (TypeError, ValueError):
            total = None

    offsets = [
        int(r["RECORD_OFFSET"])
        for r in rows
        if str(r.get("RECORD_OFFSET", "")).strip().isdigit()
    ]
    next_offset = max(offsets) + 1 if offsets else len(rows)

    if drop_noise:
        rows = [
            {
                k: v
                for k, v in r.items()
                if k
                and not k.endswith(_NOISE_SUFFIXES)
                and k not in ("RECORD_COUNT", "RECORD_OFFSET")
            }
            for r in rows
        ]

    returned = len(rows)
    return {
        "rows": rows,
        "returned": returned,
        "total": total,
        "truncated": total is not None and returned < total,
        "next_offset": next_offset,
    }
