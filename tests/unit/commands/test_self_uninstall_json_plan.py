"""`fmx self uninstall --dry-run --json`: destructive, so the plan is the only safe way to
inspect it. `--keep-backups`/`--keep-images`/`--only` only mean something if a `--json` caller
can see what SURVIVES too -- reporting only what goes would make the flags invisible to
automation deciding whether to run the real thing.
"""

import json
from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.self.uninstall import uninstall
from frappe_manager.ssl_manager.trust_store_manager import TrustStoreEntry
from frappe_manager.utils.uninstall import PathEntry, TeardownPlan

runner = CliRunner()


@pytest.fixture
def cli():
    test_app = typer.Typer()
    test_app.command("uninstall")(uninstall)
    return test_app


def _json_result(output_text: str) -> dict:
    """The one JSON document on stdout, after whatever prose the command also printed."""
    start = output_text.index("{")
    return json.JSONDecoder().raw_decode(output_text[start:])[0]["result"]


def test_dry_run_json_reports_both_removed_and_kept(cli, tmp_path):
    plan = TeardownPlan(
        benches=["erp"],
        containers=["fm__erp__frappe"],
        networks=["fm__erp__site-network"],
        volumes=["fm__erp__fm-sockets"],
        paths=[PathEntry(tmp_path / "sites" / "erp", 2048)],
        images=["ghcr.io/rtcamp/frappe-manager-frappe:v1.0.0"],
        trust=[TrustStoreEntry(store="macOS Keychain", location="login.keychain-db")],
        networks_in_use=[("fm-frontend-network", ["other-bench"])],
        images_in_use=[("ghcr.io/rtcamp/frappe-manager-mailpit:v1.0.0", "unrelated-container")],
    )

    with (
        patch("frappe_manager.commands.self.uninstall.DockerClient") as docker_cls,
        patch("frappe_manager.commands.self.uninstall.plan_teardown", return_value=plan),
        patch("frappe_manager.commands.self.uninstall.CLI_DIR", tmp_path),
    ):
        docker_cls.return_value.server_running.return_value = True
        result = runner.invoke(cli, ["--dry-run", "--json", "--keep-backups"])

    assert result.exit_code == 0, result.output
    payload = _json_result(result.output)

    removed = payload["removed"]
    assert removed["benches"] == ["erp"]
    assert removed["containers"] == ["fm__erp__frappe"]
    assert removed["networks"] == ["fm__erp__site-network"]
    assert removed["volumes"] == ["fm__erp__fm-sockets"]
    assert removed["images"] == ["ghcr.io/rtcamp/frappe-manager-frappe:v1.0.0"]
    assert removed["total_bytes"] == 2048
    assert removed["trust"] == [{"store": "macOS Keychain", "location": "login.keychain-db", "privileged": False}]

    kept = payload["kept"]
    assert kept["backups"] == str(tmp_path / "backups")
    assert kept["images"] is False
    assert kept["networks_in_use"] == [{"network": "fm-frontend-network", "benches": ["other-bench"]}]
    assert kept["images_in_use"] == [
        {"image": "ghcr.io/rtcamp/frappe-manager-mailpit:v1.0.0", "container": "unrelated-container"}
    ]


def test_dry_run_changes_nothing(cli, tmp_path):
    """`--dry-run` is the only safe way to inspect a destructive command: it must never call
    through to the removal code paths, json or not."""
    plan = TeardownPlan(benches=["erp"], containers=["fm__erp__frappe"])

    with (
        patch("frappe_manager.commands.self.uninstall.DockerClient") as docker_cls,
        patch("frappe_manager.commands.self.uninstall.plan_teardown", return_value=plan),
        patch("frappe_manager.commands.self.uninstall.CLI_DIR", tmp_path),
    ):
        docker_cls.return_value.server_running.return_value = True
        result = runner.invoke(cli, ["--dry-run", "--json"])

        assert result.exit_code == 0, result.output
        docker_cls.return_value.rm.assert_not_called()
        docker_cls.return_value.rmi.assert_not_called()


def _teardown(tmp_path, containers):
    return TeardownPlan(
        benches=["erp"],
        containers=containers,
        networks=["fm__erp__site-network"],
        volumes=["fm__erp__fm-sockets"],
        paths=[PathEntry(tmp_path / "sites" / "erp", 2048)],
        images=[],
        trust=[],
    )


def _run(cli, tmp_path, plan, *, rm_side_effect=None):
    with (
        patch("frappe_manager.commands.self.uninstall.DockerClient") as docker_cls,
        patch("frappe_manager.commands.self.uninstall.plan_teardown", return_value=plan),
        patch("frappe_manager.commands.self.uninstall.CLI_DIR", tmp_path),
    ):
        docker_cls.return_value.server_running.return_value = True
        if rm_side_effect is not None:
            docker_cls.return_value.rm.side_effect = rm_side_effect
        return runner.invoke(cli, ["--json", "--yes", "--keep-backups"])


def test_a_real_teardown_answers_with_what_went(cli, tmp_path):
    """The run that matters answered nothing at all: a caller that had just torn down its host
    got an exit code and empty stdout."""
    result = _run(cli, tmp_path, _teardown(tmp_path, ["fm__erp__frappe", "fm__erp__nginx"]))

    assert result.exit_code == 0, result.output
    payload = _json_result(result.output)
    # No `kind`: it discriminates the two dry-run shapes, and a real result is neither.
    assert "kind" not in payload
    assert payload["removed"]["containers"] == 2
    assert payload["docker"] is True
    assert payload["failures"] == []


def test_a_teardown_that_could_not_finish_is_not_reported_as_a_success(cli, tmp_path):
    """The facts ride the ERROR envelope. Printing them as a result said `ok: true` beside exit
    1 and, because a command that already answered is never answered twice, it also suppressed
    the failure envelope -- so a caller branching on `ok` read a half-finished teardown as done."""
    result = _run(
        cli,
        tmp_path,
        _teardown(tmp_path, ["fm__erp__frappe", "fm__erp__nginx"]),
        rm_side_effect=[None, RuntimeError("device busy")],
    )

    assert result.exit_code == 1, "a teardown that could not finish must exit non-zero"
    assert any("device busy" in line for line in result.output.splitlines())
