"""`fmx migrate` and `fmx services migrate` (B133): both wrap the run in the shared
drain+maintenance guard, scoped to the benches each tier actually touches, and both carry
`--no-drain`/`--no-maintenance`.
"""

import tempfile
from contextlib import contextmanager, suppress
from importlib import import_module
from pathlib import Path
from unittest.mock import MagicMock, patch

import typer

from frappe_manager.commands.migrate import migrate
from frappe_manager.commands.services.migrate import migrate_services
from frappe_manager.migration_manager.version import Version

# `frappe_manager.commands` re-exports `migrate` under the module name, shadowing the submodule
# attribute (see test_auth_migrate_shell_maintenance_contract.py), so import_module is the only
# way to reach the module itself for patching its module-level names.
migrate_mod = import_module("frappe_manager.commands.migrate")
services_migrate_mod = import_module("frappe_manager.commands.services.migrate")


def _bench_dir(root, name: str):
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "bench_config.toml").write_text(f'name = "{name}"\n')
    (path / "docker-compose.yml").write_text("services: {}\n")
    return path


def _run_migrate(benches_dir, *, guard, **kwargs):
    fm_config_manager = MagicMock()
    fm_config_manager.get_system_migration_version.return_value = Version("0.19.0")
    services_manager = MagicMock()
    services_manager.path = benches_dir
    services_manager.compose_file_manager.get_services_list.return_value = ["mariadb", "nginx-proxy"]
    ctx = MagicMock()
    ctx.obj = {"fm_config_manager": fm_config_manager, "services": services_manager}

    params = {
        "address": "a.localhost",
        "skip_backup": False,
        "skip_config_backup": False,
        "skip_db_backup": False,
        "exclude_bench": [],
        "yes": False,
        "dry_run": False,
        "rerun": False,
        "on_failure": None,
        "drain": True,
        "maintenance": True,
    }
    params.update(kwargs)

    with (
        patch.object(migrate_mod, "CLI_BENCHES_DIRECTORY", benches_dir),
        patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches_dir),
        patch.object(migrate_mod, "get_current_fm_version", return_value="0.19.0"),
        patch.object(migrate_mod, "MigrationExecutor") as executor_cls,
        patch.object(migrate_mod, "set_bench_migration_version"),
        patch.object(migrate_mod, "migration_guard", guard),
        patch.object(migrate_mod, "spinner"),
    ):
        executor_cls.return_value.execute.return_value = True
        executor_cls.return_value.migrate_benches = {}
        executor_cls.return_value.migrations = []
        executor_cls.return_value.locked_out_benches = {}
        executor_cls.return_value.parked_benches = {}
        with suppress(typer.Exit):
            migrate(ctx, **params)
    return executor_cls


def test_bench_tier_guards_only_the_target_benches():
    guard = MagicMock()
    with _patched_tmp_benches() as benches_dir:
        _bench_dir(benches_dir, "a.localhost")
        _run_migrate(benches_dir, guard=guard, address="a.localhost")

    args, kwargs = guard.call_args
    assert args[0] == ["a.localhost"]
    assert kwargs["action"] == "bench migrate"
    assert kwargs["drain"] is True
    assert kwargs["maintenance"] is True


def test_bench_tier_passes_no_drain_and_no_maintenance_through():
    guard = MagicMock()
    with _patched_tmp_benches() as benches_dir:
        _bench_dir(benches_dir, "a.localhost")
        _run_migrate(benches_dir, guard=guard, address="a.localhost", drain=False, maintenance=False)

    assert guard.call_args.kwargs["drain"] is False
    assert guard.call_args.kwargs["maintenance"] is False


def test_bench_tier_skips_the_guard_entirely_on_a_dry_run():
    guard = MagicMock()
    with _patched_tmp_benches() as benches_dir:
        _bench_dir(benches_dir, "a.localhost")
        _run_migrate(benches_dir, guard=guard, address="a.localhost", dry_run=True)

    guard.assert_not_called()


def test_bench_tier_dry_run_spinner_never_announces_a_start():
    """`--dry-run` changes nothing; the spinner wrapping it must say so, never "Starting
    migration..." -- wording an operator reading the log could mistake for a real run."""
    fm_config_manager = MagicMock()
    fm_config_manager.get_system_migration_version.return_value = Version("0.19.0")
    services_manager = MagicMock()
    services_manager.compose_file_manager.get_services_list.return_value = ["mariadb", "nginx-proxy"]
    ctx = MagicMock()
    ctx.obj = {"fm_config_manager": fm_config_manager, "services": services_manager}

    params = {
        "address": "a.localhost",
        "skip_backup": False,
        "skip_config_backup": False,
        "skip_db_backup": False,
        "exclude_bench": [],
        "yes": False,
        "dry_run": True,
        "rerun": False,
        "on_failure": None,
        "drain": True,
        "maintenance": True,
    }

    with _patched_tmp_benches() as benches_dir:
        _bench_dir(benches_dir, "a.localhost")
        services_manager.path = benches_dir
        with (
            patch.object(migrate_mod, "CLI_BENCHES_DIRECTORY", benches_dir),
            patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches_dir),
            patch.object(migrate_mod, "get_current_fm_version", return_value="0.19.0"),
            patch.object(migrate_mod, "MigrationExecutor") as executor_cls,
            patch.object(migrate_mod, "set_bench_migration_version"),
            patch.object(migrate_mod, "spinner") as spinner_mock,
        ):
            executor_cls.return_value.execute.return_value = True
            executor_cls.return_value.migrate_benches = {}
            executor_cls.return_value.migrations = []
            executor_cls.return_value.locked_out_benches = {}
            executor_cls.return_value.parked_benches = {}
            with suppress(typer.Exit):
                migrate(ctx, **params)

    message = spinner_mock.call_args.args[1]
    assert "Starting migration" not in message


def _run_migrate_services(benches_dir, *, guard, **kwargs):
    fm_config_manager = MagicMock()
    fm_config_manager.get_system_migration_version.return_value = Version("0.19.0")
    services_manager = MagicMock()
    services_manager.compose_file_manager.get_services_list.return_value = ["mariadb", "nginx-proxy"]
    ctx = MagicMock()
    ctx.obj = {"fm_config_manager": fm_config_manager, "services": services_manager}

    params = {
        "yes": False,
        "dry_run": False,
        "skip_backup": False,
        "skip_config_backup": False,
        "skip_db_backup": False,
        "on_failure": None,
        "rerun": False,
        "drain": True,
        "maintenance": True,
    }
    params.update(kwargs)

    with (
        patch.object(services_migrate_mod, "CLI_BENCHES_DIRECTORY", benches_dir),
        patch.object(services_migrate_mod, "get_current_fm_version", return_value="1.0.0"),
        patch.object(services_migrate_mod, "MigrationExecutor") as executor_cls,
        patch.object(services_migrate_mod, "migration_guard", guard),
        patch.object(services_migrate_mod, "spinner"),
    ):
        executor_cls.return_value.execute.return_value = True
        with suppress(typer.Exit):
            migrate_services(ctx, **params)
    return executor_cls


def test_services_tier_guards_every_bench_on_the_host():
    guard = MagicMock()
    with _patched_tmp_benches() as benches_dir:
        _bench_dir(benches_dir, "a.localhost")
        _bench_dir(benches_dir, "b.localhost")
        _run_migrate_services(benches_dir, guard=guard)

    args, kwargs = guard.call_args
    assert sorted(args[0]) == ["a.localhost", "b.localhost"]
    assert kwargs["action"] == "services migrate"


def test_services_tier_skips_the_guard_entirely_on_a_dry_run():
    guard = MagicMock()
    with _patched_tmp_benches() as benches_dir:
        _bench_dir(benches_dir, "a.localhost")
        _run_migrate_services(benches_dir, guard=guard, dry_run=True)

    guard.assert_not_called()


@contextmanager
def _patched_tmp_benches():
    with tempfile.TemporaryDirectory() as tmp:
        benches_dir = Path(tmp) / "sites"
        benches_dir.mkdir()
        yield benches_dir
