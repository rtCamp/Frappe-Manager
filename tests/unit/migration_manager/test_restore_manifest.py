"""
Tests for the restore procedure (RESTORE.txt) BackupManager writes next to the artifacts
it creates.

Contract defended here: the file exists whenever a session holds an artifact, names every
artifact that is actually present and nothing that has been removed or replaced, and never
echoes a backed-up file's own content (the one place a secret could otherwise leak in).
"""

import io
import tarfile
from pathlib import Path

import pytest

from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.migration_manager.restore_manifest import (
    RESTORE_FILENAME,
    RestoreManifest,
    record_datadir_backup,
    record_dump_backup,
    record_volume_backup,
    replace_with_compressed_datadir_backup,
    replace_with_compressed_volume_backup,
)


@pytest.fixture
def backup_manager(tmp_path) -> BackupManager:
    """A BackupManager writing only inside tmp_path."""
    return BackupManager(
        name="1.0.0",
        benches_dir=tmp_path / "sites",
        backup_dir=tmp_path / "backups",
    )


def make_source(tmp_path: Path, content: str = "original") -> Path:
    src = tmp_path / "sites" / "test-bench" / "bench_config.toml"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(content)
    return src


def make_dir_source(tmp_path: Path, name: str = "datadir") -> Path:
    src = tmp_path / "live" / name
    src.mkdir(parents=True, exist_ok=True)
    (src / "a.ibd").write_text("row one")
    return src


def _write_tar(archive_path: Path, top_level: str) -> None:
    """A real .tar.gz whose only member is `{top_level}/a.ibd` -- enough for
    `_tar_top_level_name` to read back the same top-level name a production archive of
    either shape would carry."""
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "w:gz") as tar:
        data = b"row"
        info = tarfile.TarInfo(name=f"{top_level}/a.ibd")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))


class TestConfigFileBackupsGetAnEntry:
    def test_the_session_dir_carries_restore_txt_naming_the_file(self, backup_manager, tmp_path):
        src = make_source(tmp_path)

        backup_data = backup_manager.backup(src, bench_name="test-bench")

        restore_path = backup_data.real_dest.parent / RESTORE_FILENAME
        assert restore_path.is_file()
        text = restore_path.read_text()
        assert backup_data.real_dest.name in text
        assert str(backup_data.src) in text

    def test_a_second_different_file_adds_its_own_entry_not_a_replacement(self, backup_manager, tmp_path):
        first_src = make_source(tmp_path, content="a")
        second_src = tmp_path / "sites" / "test-bench" / "common_site_config.json"
        second_src.write_text("{}")

        first = backup_manager.backup(first_src, bench_name="test-bench")
        second = backup_manager.backup(second_src, bench_name="test-bench")

        text = (first.real_dest.parent / RESTORE_FILENAME).read_text()
        assert first.real_dest.name in text
        assert second.real_dest.name in text

    def test_restore_txt_never_echoes_the_backed_up_file_content(self, backup_manager, tmp_path):
        """The one place a secret could leak is a config file's own content; the manifest only
        ever names paths, never reads the file it describes."""
        src = make_source(tmp_path, content="db_password = 'hunter2-should-never-appear'")

        backup_data = backup_manager.backup(src, bench_name="test-bench")

        text = (backup_data.real_dest.parent / RESTORE_FILENAME).read_text()
        assert "hunter2-should-never-appear" not in text


class TestParkedDirectoriesGetAnEntry:
    def test_a_parked_directory_is_named_with_its_own_restore_steps(self, backup_manager, tmp_path):
        src = make_dir_source(tmp_path)
        dest = tmp_path / "backups" / "parked-datadir"

        backup_data = backup_manager.park_directory(src, dest)

        text = (dest.parent / RESTORE_FILENAME).read_text()
        assert dest.name in text
        assert str(backup_data.src) in text

    def test_a_custom_description_overrides_the_generic_one(self, backup_manager, tmp_path):
        src = make_dir_source(tmp_path)
        dest = tmp_path / "backups" / "parked-datadir"

        backup_manager.park_directory(src, dest, what="The upgraded datadir, parked during rollback.")

        text = (dest.parent / RESTORE_FILENAME).read_text()
        assert "The upgraded datadir, parked during rollback." in text


class TestEntriesDisappearWithTheirArtifact:
    def test_a_moved_back_restore_removes_the_entry(self, backup_manager, tmp_path):
        src = make_dir_source(tmp_path)
        dest = tmp_path / "backups" / "parked-datadir"
        backup_data = backup_manager.park_directory(src, dest)
        src.mkdir(parents=True)

        backup_manager.restore(backup_data, force=True)

        text = (dest.parent / RESTORE_FILENAME).read_text() if (dest.parent / RESTORE_FILENAME).exists() else ""
        assert dest.name not in text, "the parked copy no longer exists once restore() moves it back"

    def test_the_file_disappears_once_its_only_entry_is_gone(self, backup_manager, tmp_path):
        src = make_dir_source(tmp_path)
        dest = tmp_path / "backups" / "parked-datadir"
        backup_data = backup_manager.park_directory(src, dest)
        src.mkdir(parents=True)
        restore_path = dest.parent / RESTORE_FILENAME
        assert restore_path.is_file()

        backup_manager.restore(backup_data, force=True)

        assert not restore_path.exists(), "a file naming nothing that still exists must not be left behind"

    def test_delete_removes_the_entry_too(self, backup_manager, tmp_path):
        """delete() always rmtrees real_dest, so it is only ever used on directory backups."""
        src = make_dir_source(tmp_path)
        backup_data = backup_manager.backup(src, bench_name="test-bench")
        restore_path = backup_data.real_dest.parent / RESTORE_FILENAME

        backup_manager.delete(backup_data)

        assert not restore_path.exists()


class TestDatadirAndVolumeAndDumpRecipes:
    """These mirror what migrate_1_0_0.py's own call sites pass: the dicts `_choose_disk_tier`
    and `_choose_volume_disk_tier` return, never a hand-built shape of this test's own."""

    def test_copy_tier_datadir_names_cp_as_the_restore_step(self, tmp_path):
        manifest = RestoreManifest(tmp_path)
        datadir = tmp_path / "live" / "mariadb"
        backup = {"tier": "copy", "path": tmp_path / "mariadb-datadir", "total_bytes": 123}

        record_datadir_backup(manifest, backup, datadir, engine_image="mariadb:10.6.18")

        text = (tmp_path / RESTORE_FILENAME).read_text()
        assert "mariadb-datadir" in text
        assert "cp -a" in text
        assert "mariadb:10.6.18" in text

    def test_archive_tier_datadir_wrapped_in_the_live_name_extracts_with_no_rename(self, tmp_path):
        """The migration-time archive is built `tar -czf dest -C datadir.parent datadir.name`,
        so its own top-level entry already matches the live datadir's name."""
        datadir = tmp_path / "live" / "mariadb" / "data"
        archive_path = tmp_path / "mariadb-datadir.tar.gz"
        _write_tar(archive_path, top_level="data")
        manifest = RestoreManifest(tmp_path)

        record_datadir_backup(manifest, {"tier": "archive", "path": archive_path, "total_bytes": 1}, datadir, "mariadb:10.6.18")

        text = (tmp_path / RESTORE_FILENAME).read_text()
        assert f"tar -xzf {archive_path} -C {datadir.parent}" in text
        assert "mv " not in text

    def test_archive_tier_datadir_wrapped_in_a_different_name_adds_a_rename(self, tmp_path):
        """A differently-named top-level entry (the shape `_compress_datadir_backup` writes,
        `tarfile.add(src, arcname=src.name)` with `src.name == "mariadb-datadir"`) must be
        renamed to the live datadir's name after extraction, or the restore lands one
        directory too deep and the engine starts on an empty datadir."""
        datadir = tmp_path / "live" / "mariadb" / "data"
        archive_path = tmp_path / "mariadb-datadir.tar.gz"
        _write_tar(archive_path, top_level="mariadb-datadir")
        manifest = RestoreManifest(tmp_path)

        record_datadir_backup(manifest, {"tier": "archive", "path": archive_path, "total_bytes": 1}, datadir, "mariadb:10.6.18")

        text = (tmp_path / RESTORE_FILENAME).read_text()
        assert f"tar -xzf {archive_path} -C {datadir.parent}" in text
        assert f"mv {datadir.parent / 'mariadb-datadir'} {datadir}" in text

    def test_volume_copy_tier_names_the_docker_volume_not_a_file(self, tmp_path):
        manifest = RestoreManifest(tmp_path)
        backup = {"tier": "copy", "volume": "fm-mariadb-data-pre-upgrade-123", "total_bytes": 1}

        record_volume_backup(manifest, backup, volume="fm-mariadb-data", engine_image="mariadb:10.6.18")

        text = (tmp_path / RESTORE_FILENAME).read_text()
        assert "fm-mariadb-data-pre-upgrade-123" in text
        assert "docker volume" in text

    def test_dump_backup_names_a_client_load_with_no_password_literal(self, tmp_path):
        manifest = RestoreManifest(tmp_path)
        dump_path = tmp_path / "global-db-all-databases-123.sql.gz"

        record_dump_backup(manifest, dump_path, engine_image="mariadb:10.6.18")

        text = (tmp_path / RESTORE_FILENAME).read_text()
        assert dump_path.name in text
        assert "mariadb:10.6.18" in text
        assert "not repeated here" in text or "password" not in text.lower().replace(
            "password already set for this install when prompted", ""
        )

    def test_dump_backup_with_a_sample_site_names_a_site_login_check(self, tmp_path):
        """A root connect and SHOW DATABASES both pass on a restored server whose site grants
        never got flushed back into memory -- a login as a real site is the one check that
        catches that state, so it must appear whenever the caller could name a site."""
        manifest = RestoreManifest(tmp_path)
        dump_path = tmp_path / "global-db-all-databases-123.sql.gz"

        record_dump_backup(manifest, dump_path, engine_image="mariadb:10.6.18", sample_site=("shop", "shop"))

        text = (tmp_path / RESTORE_FILENAME).read_text()
        assert "As a site, not just root" in text
        assert "-u'shop'" in text
        assert "shop.localhost" not in text  # the site NAME, not a guessed FQDN
        assert "not repeated here" in text
        # No literal password anywhere, same bar the root-only test above holds.
        assert "password already set for shop in its site_config.json" in text

    def test_compressing_a_copy_tier_backup_replaces_its_entry_not_adds_one(self, tmp_path):
        """Regression: `_compress_datadir_backup` writes `tarfile.add(src, arcname=src.name)`
        where `src.name` is the SESSION backup's own name ("mariadb-datadir"), not the live
        datadir's name -- so the replacement entry must instruct a rename after extraction, or
        a restore lands the data one directory too deep and the engine starts on an empty one."""
        manifest = RestoreManifest(tmp_path)
        datadir = tmp_path / "live" / "mariadb" / "data"
        old_path = tmp_path / "mariadb-datadir"
        archive_path = tmp_path / "mariadb-datadir.tar.gz"
        _write_tar(archive_path, top_level="mariadb-datadir")
        record_datadir_backup(manifest, {"tier": "copy", "path": old_path, "total_bytes": 1}, datadir, "mariadb:10.6.18")

        replace_with_compressed_datadir_backup(manifest, old_path, archive_path, datadir, "mariadb:10.6.18")

        assert manifest.names() == {archive_path.name}
        text = (tmp_path / RESTORE_FILENAME).read_text()
        assert f"Where:   {old_path}\n" not in text
        assert archive_path.name in text
        assert f"mv {datadir.parent / 'mariadb-datadir'} {datadir}" in text

    def test_compressing_a_copy_tier_volume_backup_replaces_its_entry(self, tmp_path):
        manifest = RestoreManifest(tmp_path)
        old_volume = "fm-mariadb-data-pre-upgrade-123"
        archive_path = tmp_path / "mariadb-volume.tar.gz"
        record_volume_backup(manifest, {"tier": "copy", "volume": old_volume, "total_bytes": 1}, "fm-mariadb-data", "mariadb:10.6.18")

        replace_with_compressed_volume_backup(manifest, old_volume, archive_path, "fm-mariadb-data", "mariadb:10.6.18")

        assert manifest.names() == {archive_path.name}


class TestFileFormatIsPlainText:
    def test_no_json_or_yaml_markers_in_the_file(self, backup_manager, tmp_path):
        """Read with `cat` during an outage, not parsed by any tool -- so it must not look
        like a format that needs one."""
        src = make_source(tmp_path)
        backup_data = backup_manager.backup(src, bench_name="test-bench")

        text = (backup_data.real_dest.parent / RESTORE_FILENAME).read_text()

        assert not text.strip().startswith("{")
        assert not text.strip().startswith("[")
