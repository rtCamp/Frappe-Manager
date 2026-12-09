"""v1.0.0's services tier moves ~/frappe/sites to ~/frappe/benches while every bench is
already down for `_rename_global_services`'s own cutover.

The decisions defended here are the ones whose failure mode is silent data loss or a
renewal that fails weeks later, not now:

* The move is a rename, not a copy, and the old folder is gone afterwards.
* A re-run (already on the new layout) and a resume (a previous run died mid-move, both
  folders present) must both be safe -- the second refuses rather than overwrite a
  same-named bench that disagrees between the two copies.
* A bench's recorded deploy-dump paths and acme.sh's saved `Le_Webroot` both carry the old
  absolute prefix forward unless rewritten; `Le_Webroot` is the dangerous one, because a
  miss fails silently at the NEXT renewal, not at migration time.
* The undo moves the folder back and leaves both kinds of file holding their original
  content, because the generic backup/restore loop already put that content back before
  the undo ever moves the directory.
"""

from unittest.mock import MagicMock

import pytest
import tomlkit

from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100


def _migration(backup_manager=None):
    m = MigrationV100(output_handler=MagicMock())
    m._benches_moved = False
    m.backup_manager = backup_manager if backup_manager is not None else MagicMock()
    return m


def _patch_layout(tmp_path, monkeypatch):
    """Point every module-level path constant `_move_benches_directory` reads at `tmp_path`,
    so the real `~/frappe` on the machine running the suite is never touched."""
    monkeypatch.setattr(migrate_mod, "CLI_DIR", tmp_path)
    monkeypatch.setattr(migrate_mod, "CLI_LEGACY_BENCHES_DIRECTORY", tmp_path / "sites")
    monkeypatch.setattr(migrate_mod, "CLI_SERVICES_DIRECTORY", tmp_path / "services")
    return tmp_path / "sites", tmp_path / "benches"


class TestTheMoveItself:
    def test_the_move_happens_and_the_old_folder_is_gone(self, tmp_path, monkeypatch):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        bench_dir = old_dir / "shop.localhost"
        bench_dir.mkdir(parents=True)
        (bench_dir / "docker-compose.yml").write_text("services: {}\n")
        m = _migration()

        m._move_benches_directory()

        assert not old_dir.exists()
        assert (new_dir / "shop.localhost" / "docker-compose.yml").read_text() == "services: {}\n"
        assert m._benches_moved is True
        assert m.benches_dir == new_dir
        assert m.benches_manager.benches_path == new_dir
        assert m.backup_manager.benches_dir == new_dir

    def test_a_fresh_host_with_no_benches_folder_at_all_is_a_no_op(self, tmp_path, monkeypatch):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        m = _migration()

        m._move_benches_directory()

        assert not old_dir.exists()
        assert not new_dir.exists()
        assert m._benches_moved is False

    def test_a_rerun_already_on_the_new_layout_is_a_no_op(self, tmp_path, monkeypatch):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        bench_dir = new_dir / "shop.localhost"
        bench_dir.mkdir(parents=True)
        (bench_dir / "docker-compose.yml").write_text("services: {}\n")
        m = _migration()

        m._move_benches_directory()

        assert not old_dir.exists()
        assert (bench_dir / "docker-compose.yml").read_text() == "services: {}\n"
        assert m._benches_moved is False


class TestResumingAHalfMovedHome:
    def test_a_bench_only_under_the_old_name_is_moved_across(self, tmp_path, monkeypatch):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        (old_dir / "pending.localhost").mkdir(parents=True)
        (new_dir / "already.localhost").mkdir(parents=True)
        m = _migration()

        m._move_benches_directory()

        assert not old_dir.exists()
        assert (new_dir / "pending.localhost").is_dir()
        assert (new_dir / "already.localhost").is_dir()
        assert m._benches_moved is True

    def test_the_same_bench_identical_on_both_sides_is_merged_without_raising(self, tmp_path, monkeypatch):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        (old_dir / "shop.localhost").mkdir(parents=True)
        (old_dir / "shop.localhost" / "docker-compose.yml").write_text("same\n")
        (new_dir / "shop.localhost").mkdir(parents=True)
        (new_dir / "shop.localhost" / "docker-compose.yml").write_text("same\n")
        m = _migration()

        m._move_benches_directory()

        assert not old_dir.exists()
        assert (new_dir / "shop.localhost" / "docker-compose.yml").read_text() == "same\n"

    def test_the_same_bench_differing_on_both_sides_refuses_instead_of_overwriting(self, tmp_path, monkeypatch):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        (old_dir / "shop.localhost").mkdir(parents=True)
        (old_dir / "shop.localhost" / "docker-compose.yml").write_text("old\n")
        (new_dir / "shop.localhost").mkdir(parents=True)
        (new_dir / "shop.localhost" / "docker-compose.yml").write_text("new\n")
        m = _migration()

        with pytest.raises(FrappeManagerException):
            m._move_benches_directory()

        # Refused before either copy was touched.
        assert (old_dir / "shop.localhost" / "docker-compose.yml").read_text() == "old\n"
        assert (new_dir / "shop.localhost" / "docker-compose.yml").read_text() == "new\n"
        assert m._benches_moved is False


class TestRecordedPathsAreRewritten:
    def test_a_bench_config_deploy_dump_path_is_rewritten(self, tmp_path, monkeypatch):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        bench_dir = old_dir / "shop.localhost"
        bench_dir.mkdir(parents=True)
        (bench_dir / "docker-compose.yml").write_text("services: {}\n")
        old_dump = str(bench_dir / "backups" / "migrations" / "01-Jan-24--00-00-00" / "1.0.0" / "db-shop.sql.gz")
        (bench_dir / "bench_config.toml").write_text(
            "[deployments.current]\n"
            'app_image = "repo:tag"\n'
            'deployed_at = "2024-01-01T00:00:00"\n'
            'migrate_status = "migrated"\n'
            "\n"
            "[deployments.current.backups]\n"
            f'"shop.localhost" = "{old_dump}"\n'
        )
        backup_manager = MagicMock()
        m = _migration(backup_manager)

        m._move_benches_directory()

        new_config_path = new_dir / "shop.localhost" / "bench_config.toml"
        doc = tomlkit.parse(new_config_path.read_text())
        rewritten = doc["deployments"]["current"]["backups"]["shop.localhost"]
        assert rewritten == old_dump.replace(str(old_dir), str(new_dir), 1)
        backup_manager.backup.assert_any_call(new_config_path, bench_name="shop.localhost")

    def test_an_external_dump_path_sharing_no_prefix_is_left_alone(self, tmp_path, monkeypatch):
        """Only paths that actually sit under the old benches root are rewritten -- an
        operator's own external backup location must survive untouched."""
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        bench_dir = old_dir / "shop.localhost"
        bench_dir.mkdir(parents=True)
        (bench_dir / "docker-compose.yml").write_text("services: {}\n")
        external = "/mnt/external-backups/shop.sql.gz"
        (bench_dir / "bench_config.toml").write_text(
            "[deployments.current]\n"
            'app_image = "repo:tag"\n'
            'deployed_at = "2024-01-01T00:00:00"\n'
            'migrate_status = "migrated"\n'
            "\n"
            "[deployments.current.backups]\n"
            f'"shop.localhost" = "{external}"\n'
        )
        m = _migration()

        m._move_benches_directory()

        doc = tomlkit.parse((new_dir / "shop.localhost" / "bench_config.toml").read_text())
        assert doc["deployments"]["current"]["backups"]["shop.localhost"] == external

    def test_acmesh_le_webroot_is_rewritten(self, tmp_path, monkeypatch):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        (old_dir / "shop.localhost").mkdir(parents=True)
        acmesh_home = tmp_path / "services" / "nginx-proxy" / "ssl" / "acmesh" / ".acme.sh"
        cert_dir = acmesh_home / "shop.localhost_ecc"
        cert_dir.mkdir(parents=True)
        old_webroot = str(old_dir / "shop.localhost" / "configs" / "nginx" / "html")
        conf_path = cert_dir / "shop.localhost.conf"
        conf_path.write_text(f"Le_Domain='shop.localhost'\nLe_Webroot='{old_webroot}'\nLe_Keylength=''\n")
        backup_manager = MagicMock()
        m = _migration(backup_manager)

        m._move_benches_directory()

        rewritten_webroot = old_webroot.replace(str(old_dir), str(new_dir), 1)
        text = conf_path.read_text()
        assert f"Le_Webroot='{rewritten_webroot}'" in text
        assert "Le_Domain='shop.localhost'" in text
        backup_manager.backup.assert_any_call(conf_path)

    def test_an_unquoted_le_webroot_is_rewritten_too(self, tmp_path, monkeypatch):
        """acme.sh quotes the value today, but the quoting is its own detail and a miss here
        surfaces only when a renewal fails weeks later."""
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        (old_dir / "shop.localhost").mkdir(parents=True)
        cert_dir = tmp_path / "services" / "nginx-proxy" / "ssl" / "acmesh" / ".acme.sh" / "shop.localhost_ecc"
        cert_dir.mkdir(parents=True)
        old_webroot = str(old_dir / "shop.localhost" / "configs" / "nginx" / "html")
        conf_path = cert_dir / "shop.localhost.conf"
        conf_path.write_text(f"Le_Webroot={old_webroot}\n")
        m = _migration(MagicMock())

        m._move_benches_directory()

        assert conf_path.read_text() == f"Le_Webroot={old_webroot.replace(str(old_dir), str(new_dir), 1)}\n"

    def test_a_conf_whose_webroot_names_somewhere_else_is_left_alone(self, tmp_path, monkeypatch):
        """The shared proxy's own webroot (standalone HTTP-01 domains) must never be touched."""
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        (old_dir / "shop.localhost").mkdir(parents=True)
        acmesh_home = tmp_path / "services" / "nginx-proxy" / "ssl" / "acmesh" / ".acme.sh"
        cert_dir = acmesh_home / "proxy.example.com_ecc"
        cert_dir.mkdir(parents=True)
        proxy_webroot = str(tmp_path / "services" / "nginx-proxy" / "html")
        conf_path = cert_dir / "proxy.example.com.conf"
        conf_path.write_text(f"Le_Webroot='{proxy_webroot}'\n")
        m = _migration()

        m._move_benches_directory()

        assert conf_path.read_text() == f"Le_Webroot='{proxy_webroot}'\n"


class TestUndo:
    def test_undo_moves_the_folder_back_after_the_generic_restore_loop_reverted_its_content(
        self, tmp_path, monkeypatch
    ):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        bench_dir = old_dir / "shop.localhost"
        bench_dir.mkdir(parents=True)
        (bench_dir / "docker-compose.yml").write_text("services: {}\n")
        old_dump = str(bench_dir / "backups" / "migrations" / "01-Jan-24--00-00-00" / "1.0.0" / "db-shop.sql.gz")
        config_text = (
            "[deployments.current]\n"
            'app_image = "repo:tag"\n'
            'deployed_at = "2024-01-01T00:00:00"\n'
            'migrate_status = "migrated"\n'
            "\n"
            "[deployments.current.backups]\n"
            f'"shop.localhost" = "{old_dump}"\n'
        )
        (bench_dir / "bench_config.toml").write_text(config_text)

        acmesh_home = tmp_path / "services" / "nginx-proxy" / "ssl" / "acmesh" / ".acme.sh"
        cert_dir = acmesh_home / "shop.localhost_ecc"
        cert_dir.mkdir(parents=True)
        old_webroot = str(bench_dir / "configs" / "nginx" / "html")
        conf_path = cert_dir / "shop.localhost.conf"
        conf_path.write_text(f"Le_Webroot='{old_webroot}'\n")

        m = _migration()
        m.backup_manager = BackupManager(name="1.0.0", backup_dir=tmp_path / "mig-backups", benches_dir=old_dir)

        m._move_benches_directory()
        assert not old_dir.exists()

        # Mirrors MigrationBase.down()'s generic restore loop, which runs BEFORE
        # undo_services_migrate() reaches `_undo_service_rename_services`.
        for backup in m.backup_manager.backups:
            assert m.backup_manager.restore(backup, force=True) is not None

        m._undo_move_benches_directory()

        assert old_dir.is_dir()
        assert not new_dir.exists()
        assert config_text == (bench_dir / "bench_config.toml").read_text()
        assert conf_path.read_text() == f"Le_Webroot='{old_webroot}'\n"
        assert m.benches_dir == old_dir
        assert m.benches_manager.benches_path == old_dir
        assert m.backup_manager.benches_dir == old_dir

    def test_a_backup_taken_before_the_move_still_restores_and_lets_the_folder_go_back(
        self, tmp_path, monkeypatch
    ):
        """The rename step backs up every bench's compose BEFORE this step moves the folder, so
        that record names the legacy path. Restoring it there would recreate the folder the move
        just emptied, and the undo's own move back would then refuse, stranding the host between
        layouts."""
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        bench_dir = old_dir / "shop.localhost"
        bench_dir.mkdir(parents=True)
        compose = bench_dir / "docker-compose.yml"
        compose.write_text("services: {original: true}\n")

        m = _migration()
        m.backup_manager = BackupManager(name="1.0.0", backup_dir=tmp_path / "mig-backups", benches_dir=old_dir)
        m.backup_manager.backup(compose, bench_name="shop.localhost")

        compose.write_text("services: {rewritten: true}\n")
        m._move_benches_directory()

        for backup in m.backup_manager.backups:
            assert m.backup_manager.restore(backup, force=True) is not None
        assert not old_dir.exists()
        assert (new_dir / "shop.localhost" / "docker-compose.yml").read_text() == "services: {original: true}\n"

        m._undo_move_benches_directory()

        assert old_dir.is_dir()
        assert not new_dir.exists()
        assert compose.read_text() == "services: {original: true}\n"

    def test_undo_is_a_no_op_when_nothing_was_moved(self, tmp_path, monkeypatch):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        m = _migration()

        m._undo_move_benches_directory()

        assert not old_dir.exists()
        assert not new_dir.exists()


class TestARunningBenchIsRestartedFromTheNewPath:
    def test_service_rename_services_moves_benches_between_the_rename_and_the_bench_retag(self):
        """`_move_benches_directory` must run strictly between `_rename_global_services`
        (which took every bench down) and `_migrate_all_benches_files` (which retags and
        restarts them) -- a bench the retag starts must be started from the NEW path."""
        m = _migration()
        calls = []
        m._rename_global_services = MagicMock(side_effect=lambda: calls.append("rename"))
        m._move_benches_directory = MagicMock(side_effect=lambda: calls.append("move"))
        m._migrate_all_benches_files = MagicMock(side_effect=lambda: calls.append("retag"))

        m._service_rename_services()

        assert calls == ["rename", "move", "retag"]

    def test_migrate_all_benches_files_restarts_a_running_bench_from_the_moved_benches_manager(
        self, tmp_path, monkeypatch
    ):
        old_dir, new_dir = _patch_layout(tmp_path, monkeypatch)
        bench_dir = old_dir / "shop.localhost"
        bench_dir.mkdir(parents=True)
        (bench_dir / "docker-compose.yml").write_text("services: {}\n")
        m = _migration()
        m._was_running = {"shop.localhost"}
        m._rewrite_bench_files = MagicMock()
        started = []
        m._start_bench = MagicMock(side_effect=lambda bench: started.append(bench.path))

        m._move_benches_directory()
        m._migrate_all_benches_files()

        assert started == [new_dir / "shop.localhost"]
