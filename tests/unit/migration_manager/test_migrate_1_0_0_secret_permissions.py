"""v1.0.0 services migration: the stored database passwords stop being world-readable.

They hold the MariaDB and Postgres ROOT passwords and were written with `write_text`, so they
carried the umask -- measured at 0664 inside a 0775 directory on a real install, group-WRITABLE
as well as world-readable. A migration is the only moment fmx touches that directory on a host
it did not just create.
"""

import stat
from unittest.mock import MagicMock

from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100


def _run(tmp_path, monkeypatch, modes: dict[str, int] | None, dir_mode: int = 0o775):
    services_dir = tmp_path / "services"
    secrets = services_dir / "secrets"
    if modes is not None:
        secrets.mkdir(parents=True)
        for name, mode in modes.items():
            path = secrets / name
            path.write_text("hunter2")
            path.chmod(mode)
        secrets.chmod(dir_mode)

    monkeypatch.setattr("frappe_manager.migration_manager.migrations.migrate_1_0_0.CLI_SERVICES_DIRECTORY", services_dir)
    migration = MigrationV100.__new__(MigrationV100)
    migration.output = MagicMock()
    migration._tighten_secret_permissions()
    return secrets


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_a_loose_secret_is_restricted_to_its_owner(tmp_path, monkeypatch):
    secrets = _run(tmp_path, monkeypatch, {"db_root_password.txt": 0o664, "db_password.txt": 0o644})

    assert _mode(secrets) == 0o700
    assert _mode(secrets / "db_root_password.txt") == 0o600
    assert _mode(secrets / "db_password.txt") == 0o600
    assert (secrets / "db_root_password.txt").read_text() == "hunter2"


def test_an_already_tight_install_is_left_alone(tmp_path, monkeypatch):
    """No effect line on a host that has nothing to fix -- a migration that reports work it did
    not do teaches an operator to ignore the report."""
    secrets = _run(tmp_path, monkeypatch, {"db_password.txt": 0o600}, dir_mode=0o700)

    assert _mode(secrets / "db_password.txt") == 0o600


def test_a_host_with_no_secrets_directory_is_not_an_error(tmp_path, monkeypatch):
    """`fmx services migrate` runs on hosts that never created services."""
    _run(tmp_path, monkeypatch, None)
