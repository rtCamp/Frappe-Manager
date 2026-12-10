"""Regression guard for the external-database new-site argv.

A bench with a `[database]` entry always forces (the create pipeline wrote
`site_config.json`, so the site dir exists) and always pairs that with
`--no-setup-db`, which is what makes `--force` inert. It never sends the
mariadb root password to a host fm does not own. The bench's own mariadb server
never forces at all: `sites/` is a whole-directory bind now (compose_shape.data_binds),
so there is no pre-created site directory for `--force` to populate.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from frappe_manager.site_manager.bench_config import DatabaseConfig
from frappe_manager.site_manager.exceptions import BenchOperationException
from frappe_manager.site_manager.modules.bench_site import BenchSiteManager

EXTERNAL_DB = DatabaseConfig(host="mydb.abc.rds.amazonaws.com", name="app_prod")
ROOT_PASSWORD = "mariadb-root-secret"


def _manager(captured, database_config: DatabaseConfig | None = None):
    m = object.__new__(BenchSiteManager)  # bypass __init__ (no Docker/services setup)
    m.bench_name = "fm.example.com"
    m.bench_cli_cmd = ["bench"]
    # `primary_site` is a real string, not a Mock: `create_bench_site` defaults the site it creates
    # to it and joins it into the argv, so a Mock here fails the join rather than the assertion.
    m.bench_config = MagicMock(db_name="db1", admin_pass="admin", primary_site="fm.example.com")
    # No `[database]` entry by default: the shared mariadb container, which is the bench the
    # forcing tests below are about. Left as a bare MagicMock this returns a truthy Mock
    # and every create silently takes the external branch instead.
    m.bench_config.get_database_config.return_value = database_config
    info = m.services = MagicMock()
    info.database_manager.database_server_info.password = ROOT_PASSWORD
    info.database_manager.database_server_info.host = "mariadb"
    info.database_manager.database_server_info.port = 3306
    # The per-engine accessor the new-site builder uses; a bare MagicMock reaches shlex.quote.
    info.database_server_info_for.return_value = SimpleNamespace(
        host="mariadb", port=3306, user="root", password=ROOT_PASSWORD
    )
    m.output = MagicMock()

    def _run(cmd, **_kw):
        captured.append(cmd)

    m._container_run = _run  # type: ignore[method-assign]
    return m


class _DropsNoSetupDb(list):
    """A `bench_cli_cmd` that loses `--no-setup-db` while the argv is assembled.

    Stands in for a future edit to the external branch that stops emitting the flag: that
    is the only way `--force` could travel with schema setup against a server fm does not
    own. The guard is asserted on the built argv precisely so such an edit fails loudly
    instead of dropping someone's schema.
    """

    def __add__(self, other):
        return _DropsNoSetupDb([*self, *(arg for arg in other if arg != "--no-setup-db")])

    __iadd__ = __add__


def test_the_bench_own_server_never_forces_new_site():
    """No whole-dir bind to populate, no pre-created site directory: `--force` has no
    reason to exist on this path at all anymore."""
    captured: list[str] = []
    _manager(captured).create_bench_site()
    assert "new-site" in captured[0]
    assert "--force" not in captured[0]


def test_external_create_forces_with_no_setup_db_and_no_root_password():
    captured: list[str] = []
    _manager(captured, EXTERNAL_DB).create_bench_site()
    new_site_cmd = captured[0]
    assert "new-site" in new_site_cmd
    assert "--no-setup-db" in new_site_cmd
    assert "--force" in new_site_cmd  # site dir already written; inert without schema setup
    assert "--db-root-password" not in new_site_cmd
    assert ROOT_PASSWORD not in new_site_cmd


def test_external_force_without_no_setup_db_is_refused_before_running_anything():
    captured: list[str] = []
    manager = _manager(captured, EXTERNAL_DB)
    manager.bench_cli_cmd = _DropsNoSetupDb(["bench"])

    with pytest.raises(BenchOperationException, match="drops the schema"):
        manager.create_bench_site()

    assert captured == []  # refused while still an argv, nothing reached the container


def test_new_site_never_passes_verbose():
    """`--verbose` streamed Frappe's pre-bootstrap probe traceback (installer.py's
    `get_system_timezone` "Error in query") on every create: a ~70-line benign-looking stack
    that reads exactly like a real failure. Dropping the flag loses that noise without touching
    the identical shape that really IS the first evidence of a failed new-site."""
    captured: list[str] = []
    _manager(captured).create_bench_site()
    assert "--verbose" not in captured[0]

    captured_external: list[str] = []
    _manager(captured_external, EXTERNAL_DB).create_bench_site()
    assert "--verbose" not in captured_external[0]
