"""HTTP client for the NOMIS API, including credential handling.

Authentication is a single query parameter, ``uid``. NOMIS treats it as a
password, so it is resolved from the environment or a config file at startup
and injected here. It is never a tool parameter and never reaches the model:
:func:`redact` strips it from any URL that goes back in a tool result.

Anonymous requests are capped at 25,000 cells. A valid ``uid`` lifts that cap,
which is the whole reason this module exists rather than a bare httpx call.
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Any

import httpx
import yaml

BASE_URL = "https://www.nomisweb.co.uk/api/v01"
ANONYMOUS_CELL_LIMIT = 25_000
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
_UID_LITERAL = re.compile(r"""^\s*uid\s*:\s*['"]?(0x[0-9a-fA-F]+)['"]?""", re.MULTILINE)


class NomisError(RuntimeError):
    """A NOMIS request failed in a way the caller should see."""


def load_uid() -> str | None:
    """Resolve the NOMIS unique ID.

    Order: ``NOMIS_UID`` environment variable, then a YAML config file named
    by ``NOMIS_CONFIG_FILE``. The file layout matches the one already read by
    ``nomis_codes.R`` via ``config::get("uid", config = "nomis")``::

        nomis:
          uid: 0x...

    Returns None when no credential is configured, which is a working but
    cell-limited state rather than an error.
    """
    env = os.environ.get("NOMIS_UID", "").strip()
    if env:
        return env

    config_path = os.environ.get("NOMIS_CONFIG_FILE", "").strip()
    if not config_path:
        return None

    path = Path(config_path).expanduser()
    if not path.is_file():
        return None

    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    section = data.get("nomis") or {}
    uid = section.get("uid") if isinstance(section, dict) else None
    if uid is None:
        return None

    if not isinstance(uid, str):
        # YAML 1.1 parses an unquoted 0x... key as a hex integer, which would
        # send a mangled uid and silently demote us to anonymous. Recover the
        # literal token from the file instead.
        literal = _UID_LITERAL.search(text)
        if literal:
            return literal.group(1)
        if isinstance(uid, int):
            return f"0x{uid:x}"
    return str(uid).strip()


def redact(url: str, uid: str | None) -> str:
    """Remove the credential from a URL before it is shown to anyone."""
    if not uid:
        return url
    return url.replace(uid, "0x***REDACTED***")


class NomisClient:
    """Async NOMIS client with credential injection and retry.

    NOMIS rate-limits concurrent requests without publishing the threshold, so
    the connection pool is deliberately small and retries back off.
    """

    def __init__(
        self,
        uid: str | None = None,
        base_url: str = BASE_URL,
        timeout: float = 60.0,
        max_retries: int = 3,
    ) -> None:
        self.uid = uid if uid is not None else load_uid()
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self._client = httpx.AsyncClient(
            timeout=timeout,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            headers={"User-Agent": "nomis-mcp/0.1 (+https://www.nomisweb.co.uk)"},
            follow_redirects=True,
        )

    @property
    def authenticated(self) -> bool:
        return bool(self.uid)

    def _params(self, params: dict[str, Any] | None) -> dict[str, Any]:
        merged = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        if self.uid:
            merged["uid"] = self.uid
        return merged

    async def _request(
        self, path: str, params: dict[str, Any] | None
    ) -> httpx.Response:
        url = f"{self.base_url}/{path.lstrip('/')}"
        merged = self._params(params)
        last_error: Exception | None = None

        for attempt in range(self.max_retries):
            try:
                response = await self._client.get(url, params=merged)
            except httpx.HTTPError as exc:
                last_error = exc
            else:
                if response.status_code not in _RETRY_STATUS:
                    if response.status_code >= 400:
                        raise NomisError(
                            f"NOMIS returned HTTP {response.status_code} for "
                            f"{redact(str(response.url), self.uid)}: "
                            f"{response.text[:300]}"
                        )
                    return response
                last_error = NomisError(f"NOMIS returned HTTP {response.status_code}")

            if attempt < self.max_retries - 1:
                await asyncio.sleep(2**attempt)

        raise NomisError(
            f"NOMIS request failed after {self.max_retries} attempts: {last_error}"
        )

    async def get_json(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        response = await self._request(path, params)
        try:
            return response.json()
        except ValueError as exc:
            raise NomisError(
                f"Expected JSON from {redact(str(response.url), self.uid)}, "
                f"got {response.headers.get('content-type')}"
            ) from exc

    async def get_csv(
        self, path: str, params: dict[str, Any] | None = None
    ) -> tuple[str, str]:
        """Return ``(csv_text, redacted_url)``."""
        response = await self._request(path, params)
        return response.text, redact(str(response.url), self.uid)

    async def download_csv(
        self, path: str, params: dict[str, Any] | None, destination: Path
    ) -> tuple[int, int]:
        """Stream a CSV to disc. Returns ``(bytes_written, data_rows)``.

        Streaming matters here: an unrestricted authenticated query can run to
        hundreds of megabytes, which must never be held in memory or context.
        """
        url = f"{self.base_url}/{path.lstrip('/')}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        newlines = 0

        async with self._client.stream(
            "GET", url, params=self._params(params)
        ) as response:
            if response.status_code >= 400:
                await response.aread()
                raise NomisError(
                    f"NOMIS returned HTTP {response.status_code} for "
                    f"{redact(str(response.url), self.uid)}"
                )
            with destination.open("wb") as handle:
                async for chunk in response.aiter_bytes():
                    handle.write(chunk)
                    written += len(chunk)
                    newlines += chunk.count(b"\n")

        return written, max(newlines - 1, 0)

    async def probe_cell_limit(self) -> dict[str, Any]:
        """Test empirically whether the 25,000-cell cap is lifted.

        Requests a single narrow column for a query known to match roughly 1.7
        million records. Anonymous callers get exactly 25,000 rows back with
        HTTP 200 and no error, so row count is the only reliable signal.
        """
        params = {
            "geography": "TYPE151",
            "sex": "5,6,7",
            "item": "1,2,3,4",
            "measures": "20100,20201",
            "time": "latest,previous",
            "select": "record_count",
            "RecordLimit": ANONYMOUS_CELL_LIMIT + 1,
        }
        text, url = await self.get_csv("dataset/NM_1_1.data.csv", params)
        rows = max(text.count("\n") - 1, 0)
        return {
            "rows_returned": rows,
            "cell_limit_lifted": rows > ANONYMOUS_CELL_LIMIT,
            "probe_url": url,
        }

    async def aclose(self) -> None:
        await self._client.aclose()
