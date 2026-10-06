"""Credential handling tests. The uid is a password; these guard its handling."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
import respx

from nomis_mcp.client import BASE_URL, NomisClient, load_uid, redact

FAKE_UID = "0xdeadbeefcafe"


def test_load_uid_prefers_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOMIS_UID", FAKE_UID)
    assert load_uid() == FAKE_UID


def test_load_uid_reads_r_style_config_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Same layout as the config.yml already read by nomis_codes.R."""
    config = tmp_path / "config.yml"
    config.write_text(f'nomis:\n  uid: "{FAKE_UID}"\n', encoding="utf-8")
    monkeypatch.delenv("NOMIS_UID", raising=False)
    monkeypatch.setenv("NOMIS_CONFIG_FILE", str(config))
    assert load_uid() == FAKE_UID


def test_load_uid_returns_none_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NOMIS_UID", raising=False)
    monkeypatch.delenv("NOMIS_CONFIG_FILE", raising=False)
    assert load_uid() is None


def test_load_uid_tolerates_missing_config_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("NOMIS_UID", raising=False)
    monkeypatch.setenv("NOMIS_CONFIG_FILE", str(tmp_path / "absent.yml"))
    assert load_uid() is None


def test_redact_removes_credential_from_url() -> None:
    url = f"https://www.nomisweb.co.uk/api/v01/dataset/NM_1_1.data.csv?uid={FAKE_UID}"
    assert FAKE_UID not in redact(url, FAKE_UID)
    assert "REDACTED" in redact(url, FAKE_UID)


def test_uid_is_injected_into_every_request() -> None:
    client = NomisClient(uid=FAKE_UID)
    assert client._params({"geography": "TYPE424"}) == {
        "geography": "TYPE424",
        "uid": FAKE_UID,
    }


def test_anonymous_client_sends_no_uid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOMIS_UID", raising=False)
    monkeypatch.delenv("NOMIS_CONFIG_FILE", raising=False)
    client = NomisClient(uid=None)
    assert "uid" not in client._params({"geography": "TYPE424"})
    assert client.authenticated is False


def test_empty_parameters_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOMIS_UID", raising=False)
    monkeypatch.delenv("NOMIS_CONFIG_FILE", raising=False)
    client = NomisClient(uid=None)
    assert client._params({"sex": "", "item": None, "measures": "20100"}) == {
        "measures": "20100"
    }


def test_load_uid_survives_yaml_hex_coercion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """YAML 1.1 reads an unquoted 0x... value as an integer.

    Left uncorrected this sends a mangled uid, and NOMIS answers as if the
    caller were anonymous: truncated data, HTTP 200, no error.
    """
    config = tmp_path / "config.yml"
    config.write_text("nomis:\n  uid: 0x1a2b3c\n", encoding="utf-8")
    monkeypatch.delenv("NOMIS_UID", raising=False)
    monkeypatch.setenv("NOMIS_CONFIG_FILE", str(config))
    assert load_uid() == "0x1a2b3c"


def test_load_uid_reads_quoted_hex_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "config.yml"
    config.write_text('nomis:\n  uid: "0x1a2b3c"\n', encoding="utf-8")
    monkeypatch.delenv("NOMIS_UID", raising=False)
    monkeypatch.setenv("NOMIS_CONFIG_FILE", str(config))
    assert load_uid() == "0x1a2b3c"


@pytest.mark.asyncio
@respx.mock
async def test_request_logging_does_not_expose_uid(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """httpx logs every request URL at INFO, uid included.

    The server logs to stderr at INFO, and Claude Code keeps MCP stderr in its
    log files, so the httpx logger must stay above INFO.
    """
    import nomis_mcp.server  # noqa: F401  applies the server's logging config

    respx.get(url__startswith=BASE_URL).mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    caplog.set_level(logging.INFO)
    client = NomisClient(uid=FAKE_UID)
    await client.get_json("dataset/NM_1_1.def.sdmx.json")
    await client.aclose()
    assert FAKE_UID not in caplog.text
