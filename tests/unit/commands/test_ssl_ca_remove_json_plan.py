"""`fmx ssl ca remove --dry-run --json`: destructive (it un-trusts the dev CA host-wide, and
`--delete-ca` removes the key), so the plan is the only safe way to inspect it. The
`trusted_stores` shape must match `fmx ssl ca status`'s so the two agree on one CA.
"""

import json
from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.ssl.ca.remove import ca_remove
from frappe_manager.ssl_manager.trust_store_manager import TrustStoreEntry

runner = CliRunner()


@pytest.fixture
def cli():
    test_app = typer.Typer()
    test_app.command("remove")(ca_remove)
    return test_app


def _json_result(output_text: str) -> dict:
    """The one JSON document on stdout, after whatever prose the command also printed."""
    start = output_text.index("{")
    return json.JSONDecoder().raw_decode(output_text[start:])[0]["result"]


def test_dry_run_json_names_the_same_stores_as_the_prose(cli, tmp_path):
    entries = [
        TrustStoreEntry(store="macOS Keychain", location="login.keychain-db", fingerprint="AA:BB"),
        TrustStoreEntry(store="NSS (Firefox)", location="~/.mozilla/firefox/profile", privileged=True),
    ]
    paths = type("Paths", (), {"cert": tmp_path / "ca.pem", "key": tmp_path / "ca.key", "sentinel": tmp_path / ".sentinel"})()
    paths.cert.write_text("cert")
    paths.key.write_text("key")
    # sentinel left absent: only an EXISTING path is a "would delete", same filter the prose uses.

    with (
        patch("frappe_manager.commands.ssl.ca.remove.ca_paths", return_value=paths),
        patch("frappe_manager.commands.ssl.ca.remove.TrustStoreManager") as manager_cls,
    ):
        manager_cls.return_value.find.return_value = entries
        result = runner.invoke(cli, ["--dry-run", "--json", "--delete-ca"])

    assert result.exit_code == 0, result.output
    payload = _json_result(result.output)

    assert payload["trusted_stores"] == [
        {"store": "macOS Keychain", "location": "login.keychain-db", "fingerprint": "AA:BB", "privileged": False},
        {"store": "NSS (Firefox)", "location": "~/.mozilla/firefox/profile", "fingerprint": None, "privileged": True},
    ]
    assert payload["delete_ca"] is True
    assert sorted(payload["paths"]) == sorted([str(paths.cert), str(paths.key)])


def test_dry_run_changes_nothing(cli, tmp_path):
    """`--dry-run` is the only safe way to inspect this command: it must never call through to
    the actual trust-store removal, json or not."""
    paths = type("Paths", (), {"cert": tmp_path / "ca.pem", "key": tmp_path / "ca.key", "sentinel": tmp_path / ".sentinel"})()

    with (
        patch("frappe_manager.commands.ssl.ca.remove.ca_paths", return_value=paths),
        patch("frappe_manager.commands.ssl.ca.remove.TrustStoreManager") as manager_cls,
    ):
        manager_cls.return_value.find.return_value = []
        result = runner.invoke(cli, ["--dry-run", "--json"])

        assert result.exit_code == 0, result.output
        manager_cls.return_value.uninstall.assert_not_called()
