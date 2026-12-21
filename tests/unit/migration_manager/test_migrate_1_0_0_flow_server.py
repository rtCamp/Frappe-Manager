"""Frappe forks `bench flow-server` from its own after_install/after_migrate hooks, detached from
the container that ran `bench new-site`/`migrate` -- nothing restarts it, so it dies with the
container on every restart. The 1.0.0 migration brings an existing bench over to a supervised
copy the same way a fresh `fmx create` does: `flow_server = true` in bench_config.toml,
`flow_server_manager = "supervisor"` in common_site_config.json, and a re-rendered supervisor
split conf.
"""

import json
from unittest.mock import MagicMock

import pytest
import tomlkit

from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

BASE = """name = "shop.localhost"
developer_mode = false
admin_tools = false
environment = "prod"
runtime = "mount"
"""


@pytest.fixture
def step():
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor, no backups
    migration.output = MagicMock()
    migration.backup_manager = MagicMock()
    migration.backup_manager.backups = []
    return migration


def _bench(tmp_path, config_text: str = BASE, common: dict | None = None):
    bench_path = tmp_path / "shop.localhost"
    sites_dir = bench_path / "workspace" / "frappe-bench" / "sites"
    sites_dir.mkdir(parents=True)
    (bench_path / "bench_config.toml").write_text(config_text)
    (sites_dir / "common_site_config.json").write_text(
        json.dumps(common if common is not None else {"db_host": "mariadb"})
    )
    bench = MagicMock()
    bench.path = bench_path
    bench.name = "shop.localhost"
    return bench


def _common(bench):
    path = bench.path / "workspace" / "frappe-bench" / "sites" / "common_site_config.json"
    return json.loads(path.read_text())


def _config(bench):
    return tomlkit.parse((bench.path / "bench_config.toml").read_text())


def _conf_path(bench):
    return bench.path / "workspace" / "frappe-bench" / "config" / "flow-server.fm.supervisor.conf"


def test_writes_flow_server_true_into_bench_config(step, tmp_path):
    bench = _bench(tmp_path)

    step._configure_flow_server(bench)

    assert _config(bench)["flow_server"] is True


def test_points_common_site_config_at_supervisor(step, tmp_path):
    bench = _bench(tmp_path)

    step._configure_flow_server(bench)

    assert _common(bench)["flow_server_manager"] == "supervisor"


def test_other_common_site_config_keys_survive(step, tmp_path):
    bench = _bench(tmp_path, common={"db_host": "mariadb", "redis_queue": "redis://x:6379/1"})

    step._configure_flow_server(bench)

    data = _common(bench)
    assert data["db_host"] == "mariadb"
    assert data["redis_queue"] == "redis://x:6379/1"


def test_rerenders_the_supervisor_split_conf(step, tmp_path):
    bench = _bench(tmp_path)

    step._configure_flow_server(bench)

    assert "program:frappe-bench-frappe-flow-server" in _conf_path(bench).read_text()


def test_is_idempotent(step, tmp_path):
    bench = _bench(tmp_path)
    step._configure_flow_server(bench)
    first_config = (bench.path / "bench_config.toml").read_text()
    first_common = _common(bench)
    first_conf = _conf_path(bench).read_text()

    step._configure_flow_server(bench)

    assert (bench.path / "bench_config.toml").read_text() == first_config
    assert _common(bench) == first_common
    assert _conf_path(bench).read_text() == first_conf


def test_a_bench_an_operator_already_turned_off_stays_off_on_a_retry(step, tmp_path):
    """A retried/resumed migration run must not reverse a value changed in between attempts."""
    bench = _bench(tmp_path)
    step._configure_flow_server(bench)
    doc = _config(bench)
    doc["flow_server"] = False
    (bench.path / "bench_config.toml").write_text(tomlkit.dumps(doc))
    _conf_path(bench).unlink()  # the off toggle's own re-render would have dropped it

    step._configure_flow_server(bench)

    assert _config(bench)["flow_server"] is False
    assert not _conf_path(bench).exists()


def test_a_bench_without_bench_config_is_skipped(step, tmp_path):
    bench = MagicMock()
    bench.path = tmp_path
    bench.name = "shop.localhost"

    step._configure_flow_server(bench)  # must not raise

    assert not (tmp_path / "bench_config.toml").exists()


def test_a_bench_without_common_site_config_still_gets_the_bench_config_key(step, tmp_path):
    bench_path = tmp_path / "shop.localhost"
    bench_path.mkdir()
    (bench_path / "bench_config.toml").write_text(BASE)
    bench = MagicMock()
    bench.path = bench_path
    bench.name = "shop.localhost"

    step._configure_flow_server(bench)  # must not raise

    assert tomlkit.parse((bench_path / "bench_config.toml").read_text())["flow_server"] is True


def test_an_unloadable_bench_config_warns_and_skips_the_rerender(step, tmp_path):
    """`runtime` is an invalid enum value: BenchConfig.import_from_toml cannot build it, so the
    supervisor re-render has to be skipped rather than crash the whole migration over one bench."""
    bad = 'name = "shop.localhost"\ndeveloper_mode = false\nadmin_tools = false\nenvironment = "prod"\nruntime = "not-a-runtime"\n'
    bench = _bench(tmp_path, config_text=bad)

    step._configure_flow_server(bench)

    step.output.warning.assert_called_once()
    assert not _conf_path(bench).exists()


def test_undo_drops_the_flow_conf_the_migration_rendered(step, tmp_path):
    """The rollback re-renders from the restored config rather than deleting files, so a bench
    whose config says the daemon is off loses the conf and keeps every other program."""
    bench = _bench(tmp_path)
    step._configure_flow_server(bench)
    assert _conf_path(bench).exists()

    cfg = bench.path / "bench_config.toml"
    cfg.write_text(cfg.read_text().replace("flow_server = true", "flow_server = false"))
    step.undo_bench_migrate(bench)

    assert not _conf_path(bench).exists()
    assert (_conf_path(bench).parent / "web.fm.supervisor.conf").exists()


def test_undo_is_harmless_when_nothing_was_rendered(step, tmp_path):
    bench = _bench(tmp_path)

    step.undo_bench_migrate(bench)  # must not raise with nothing on disk
