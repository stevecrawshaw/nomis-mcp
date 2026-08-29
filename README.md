# nomis-mcp

An MCP server for the [NOMIS API](https://www.nomisweb.co.uk/api/v01/help), the ONS
labour market and census data service. Six tools shaped around the discovery chain
NOMIS actually requires, rather than a one-to-one mapping of its endpoints.

## Why hand-written tools

NOMIS publishes 1,617 datasets sharing 482 distinct dimension concepts. Only
`measures` and `freq` appear in all of them, `geography` in 1,586. No fixed
OpenAPI parameter list covers that, so auto-generating tools from a spec cannot
work. The useful unit of work is a four-step chain: search datasets, read the
dimensions of one, resolve codes, fetch.

## Setup

```bash
uv sync
cp .env.example .env    # then add your key
```

### The API key matters more than it looks

Without a key you are an anonymous user capped at 25,000 cells. NOMIS enforces
that cap by returning **HTTP 200 with a body cut short and no error of any kind**.
A query matching 1.7 million records comes back as 25,000 rows that look complete.

Get a key by signing in at nomisweb.co.uk, opening My Account, and copying the
unique ID (starts with `0x`). Supply it either way:

```bash
NOMIS_UID="0x..."                        # quote it, see below
NOMIS_CONFIG_FILE=~/projects/config.yml  # or reuse the R project's config
```

`NOMIS_CONFIG_FILE` reads the same layout `nomis_codes.R` uses:

```yaml
nomis:
  uid: "0x1a2b3c"
```

**Quote the value.** YAML 1.1 reads unquoted `0x1a2b3c` as the integer `1715004`,
which would send a mangled key and silently demote you to anonymous. The loader
recovers the literal token anyway, and there is a test for it, but quoting is
clearer.

Run `check_auth` to confirm. It probes a known-large query and reports whether the
cap is actually lifted, rather than trusting that a key is present.

## Register with Claude Code

```json
{
  "mcpServers": {
    "nomis": {
      "command": "uv",
      "args": ["run", "--directory", "/home/steve/projects/nomis-mcp",
               "python", "-m", "nomis_mcp.server"],
      "env": {
        "NOMIS_UID": "0x...",
        "NOMIS_OUTPUT_DIR": "~/nomis-downloads"
      }
    }
  }
}
```

## Tools

| Tool | Purpose |
|---|---|
| `check_auth` | Report key status and empirically test the 25,000-cell cap |
| `search_datasets` | Find datasets by keyword, with status and last-updated |
| `get_dataset_dimensions` | List a dataset's filterable dimensions and geography types |
| `search_codes` | Resolve names to the opaque numeric codes fetches need |
| `fetch_data` | Fetch observations, capped and truncation-checked |
| `fetch_data_to_file` | Stream an unrestricted query to CSV on disc |

### Worked example

Claimant count for Bristol, latest month:

```python
search_datasets("claimant")                       # -> NM_1_1
get_dataset_dimensions("NM_1_1")                  # -> geography, time, sex, item, measures
search_codes("NM_1_1", "geography")               # -> TYPE424 = local authorities (April 2023)
search_codes("NM_1_1", "geography", "bristol", "TYPE424")
                                                  # -> 1778384919, E06000023
fetch_data("NM_1_1", {"geography": "1778384919", "sex": "7",
                      "item": "1", "measures": "20100", "time": "latest"})
                                                  # -> 626, July 2026
```

Geography takes two steps deliberately. Searching the geography codelist without a
type returns nothing and reports success, because the top of that hierarchy holds
only a few country nodes. `search_codes` routes around this by returning the type
list instead.

## Silent failures this server guards against

NOMIS answers many bad requests with HTTP 200. Each of these is handled explicitly
and has a test or an error path:

| Input | NOMIS response | Handling |
|---|---|---|
| Oversized query | 200, body truncated at the cap | `RECORD_COUNT` compared to rows returned, `truncated` flag plus a warning in the reply |
| Unknown dataset id | 200, `{"overview": {"id": "NM_NOPE"}}` | Absence of a name raises `ToolError` |
| Unknown dimension name | 200, empty body | Empty body raises `ToolError` naming the likely cause |
| Search without wildcards | 200, no matches | Wildcards added automatically |
| Geography search above a type | 200, empty codelist | Returns the geography type list instead |

## Development

```bash
uv run pytest        # 20 tests, fixtures captured from the live API 2026-08-29
uv run ruff check src tests
uv run mypy src
```

`parse.py` holds no network calls, so the SDMX and CSV handling is tested against
fixtures in `tests/fixtures/`.

## Scope

Exploratory querying inside Claude. The `nomisdata` R package remains the analysis
path; `fetch_data_to_file` is the handover point. Not implemented: jsonstat output,
spatial/KML fetch (1,000-cell cap), response caching.
