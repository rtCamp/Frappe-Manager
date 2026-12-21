"""`fmx migrate --dry-run --json` and `fmx services migrate --dry-run --json`: a "nothing to do"
answer must still be a document on stdout, not an empty one -- an agent scripting against either
command cannot tell "nothing pending" from "crashed" otherwise. The rich "here is what would
migrate" plan is proven against the shared engine in
tests/unit/migration_manager/test_migration_executor.py; these cover the command's own
"nothing to do" branches.
"""

import json
from importlib import import_module
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.migration_manager.version import Version

migrate_mod = import_module("frappe_manager.commands.migrate")
services_migrate_mod = import_module("frappe_manager.commands.services.migrate")
migrate = migrate_mod.migrate
migrate_services = services_migrate_mod.migrate_services

runner = CliRunner()


def _json_result(output_text: str) -> dict:
    """The one JSON document on stdout, after whatever prose the command also printed."""
    start = output_text.index("{")
    return json.JSONDecoder().raw_decode(output_text[start:])[0]["result"]


@pytest.fixture
def migrate_cli():
    app = typer.Typer()
    app.command()(migrate)
    return app


@pytest.fixture
def services_migrate_cli():
    app = typer.Typer()
    app.command()(migrate_services)
    return app


def test_migrate_with_no_target_benches_reports_an_empty_plan(migrate_cli, tmp_path):
    fm_config_manager = MagicMock()
    fm_config_manager.get_system_migration_version.return_value = Version("1.0.0")
    services_manager = MagicMock()
    services_manager.path = tmp_path
    services_manager.compose_file_manager.get_services_list.return_value = ["mariadb", "nginx-proxy"]

    with (
        patch.object(migrate_mod, "get_current_fm_version", return_value="1.0.0"),
        patch.object(migrate_mod, "resolve_bench_targets", return_value=[]),
    ):
        result = runner.invoke(
            migrate_cli,
            ["all", "--dry-run", "--json"],
            obj={"fm_config_manager": fm_config_manager, "services": services_manager},
        )

    assert result.exit_code == 0, result.output
    assert _json_result(result.output) == {"kind": "plan", "migrations": [], "benches": []}


def test_services_migrate_already_up_to_date_reports_its_version_not_an_empty_stdout(services_migrate_cli):
    fm_config_manager = MagicMock()
    fm_config_manager.get_system_migration_version.return_value = Version("1.0.0")
    services_manager = MagicMock()
    services_manager.compose_file_manager.get_services_list.return_value = ["mariadb", "nginx-proxy"]

    with patch.object(services_migrate_mod, "get_current_fm_version", return_value="1.0.0"):
        result = runner.invoke(
            services_migrate_cli,
            ["--dry-run", "--json"],
            obj={"fm_config_manager": fm_config_manager, "services": services_manager},
        )

    assert result.exit_code == 0, result.output
    assert _json_result(result.output) == {"kind": "plan", "status": "up_to_date", "from_version": "1.0.0", "migrations": []}
