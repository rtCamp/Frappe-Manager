"""`_baseline_a_new_host` (metadata_manager.py): the new-host guard that stamps
`[schema].version` the first time `fm_config.toml` is written. Driven against the real
`FMConfigManager` and real temp files throughout -- a mocked writer is exactly how the bug
this guards against (a false "migration complete" stamp on a host with pre-existing state)
kept passing its own tests.
"""

from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.migration_manager.version import Version
from frappe_manager.utils.helpers import get_current_fm_version


def _config(tmp_path):
    return FMConfigManager.import_from_toml(tmp_path / "fm_config.toml")


def test_a_genuinely_empty_host_is_baselined(tmp_path):
    """No sites/, no services/ at all: this IS a brand new host, and must be stamped current
    so the next command does not read an absent ledger as 0.0.0 and refuse."""
    config = _config(tmp_path)

    config.export_to_toml()

    reloaded = FMConfigManager.import_from_toml(tmp_path / "fm_config.toml")
    assert reloaded.get_system_migration_version() == Version(get_current_fm_version())


def test_a_pre_existing_services_compose_blocks_baselining_even_with_no_benches(tmp_path):
    """The exact shape that produced the release blocker: `sites/` empty or absent, but
    `services/docker-compose.yml` already on disk from before this config existed. Stamping
    this host as current would make the real rename the only thing standing between it and
    a renamed install unreachable -- `fm services migrate` would see 'already current' and
    never touch the legacy compose."""
    services_dir = tmp_path / "services"
    services_dir.mkdir()
    (services_dir / "docker-compose.yml").write_text("services:\n  global-db:\n    image: mariadb:10.6\n")

    config = _config(tmp_path)
    config.export_to_toml()

    reloaded = FMConfigManager.import_from_toml(tmp_path / "fm_config.toml")
    assert reloaded.get_system_migration_version() == Version("0.0.0")


def test_an_empty_services_directory_a_previous_run_left_behind_still_baselines(tmp_path):
    """The directory alone must not count as pre-existing state: a halted first install or an
    `fmx self uninstall` that could not remove root-owned cache dirs leaves `services/` behind
    with no compose file in it, and that shape is indistinguishable from a brand new host."""
    (tmp_path / "services").mkdir()

    config = _config(tmp_path)
    config.export_to_toml()

    reloaded = FMConfigManager.import_from_toml(tmp_path / "fm_config.toml")
    assert reloaded.get_system_migration_version() == Version(get_current_fm_version())


def test_a_bench_beside_the_config_blocks_baselining(tmp_path):
    """Pins the pre-existing bench guard: two independent conditions must both gate the
    stamp now, so a fix to the services check above cannot silently drop this one."""
    sites_dir = tmp_path / "sites"
    (sites_dir / "mybench").mkdir(parents=True)

    config = _config(tmp_path)
    config.export_to_toml()

    reloaded = FMConfigManager.import_from_toml(tmp_path / "fm_config.toml")
    assert reloaded.get_system_migration_version() == Version("0.0.0")
