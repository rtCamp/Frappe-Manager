"""The named-volume disk gate `_choose_volume_disk_tier` consults, and the real-daemon-name
resolver `_global_db_volume` it (and the backup/rollback ladder) depend on. Mirrors
`test_engine_disk_gate.py`'s bind-mount coverage, but every size comes from a volume, never a
host path -- on macOS the volume lives inside the Docker Desktop VM, not on any disk this
process can `shutil.disk_usage` its way into.
"""

import shutil
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import DISK_SAFETY_FLOOR_BYTES, MigrationV100


@pytest.fixture
def step():
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor, no backups
    migration.output = MagicMock()
    return migration


def test_ample_docker_storage_chooses_the_full_copy_tier(step, tmp_path, monkeypatch):
    session_dir = tmp_path / "session"
    monkeypatch.setattr(step, "_volume_total_bytes", lambda _v: 4096)
    monkeypatch.setattr(step, "_volume_free_bytes", lambda: 10**12)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=10**12))

    decision = step._choose_volume_disk_tier("mariadb-data", session_dir)

    assert decision["tier"] == "copy"
    assert decision["total_bytes"] == 4096


def test_little_docker_storage_falls_back_to_the_archive_tier_on_the_host_disk(step, tmp_path, monkeypatch):
    """Not enough room in docker's own storage for a full copy, but the archive's host
    destination (session_dir, a real path this process can see) has room for the smaller,
    sampled-through-gzip estimate."""
    session_dir = tmp_path / "session"
    monkeypatch.setattr(step, "_volume_total_bytes", lambda _v: 2 * 1024 * 1024)
    monkeypatch.setattr(step, "_volume_free_bytes", lambda: 1024)  # docker storage is nearly full
    monkeypatch.setattr(step, "_estimate_volume_archive_bytes", lambda *_a: 1024)
    host_free = DISK_SAFETY_FLOOR_BYTES + 2048
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=host_free))

    decision = step._choose_volume_disk_tier("mariadb-data", session_dir)

    assert decision["tier"] == "archive"
    assert decision["estimated_archive_bytes"] == 1024


def test_too_little_space_anywhere_refuses_and_names_skip_db_backup(step, tmp_path, monkeypatch):
    session_dir = tmp_path / "session"
    monkeypatch.setattr(step, "_volume_total_bytes", lambda _v: 4096)
    monkeypatch.setattr(step, "_volume_free_bytes", lambda: 1024)
    monkeypatch.setattr(step, "_estimate_volume_archive_bytes", lambda *_a: 10**9)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=1024))

    with pytest.raises(FrappeManagerException, match="--skip-db-backup"):
        step._choose_volume_disk_tier("mariadb-data", session_dir)


def test_verify_volume_copy_catches_a_short_copy(step, monkeypatch):
    """A file the copy got wrong is the failure this refuses on."""
    monkeypatch.setattr(MigrationV100, "_volume_file_diff", staticmethod(lambda *_a: "< 200 a\n> 50 a\n"))

    with pytest.raises(FrappeManagerException, match="does not match its source"):
        step._verify_volume_copy("mariadb-data", "mariadb-data-pre-upgrade-TS")


def test_a_byte_perfect_copy_is_not_refused_over_directory_inode_size(step, monkeypatch):
    """`du` counts each DIRECTORY's own size, which tracks the order entries were written, so
    `cp -a` rebuilding a schema directory made a correct copy measure 61,440 bytes bigger and
    refused a real upgrade. Only the per-file listing decides."""
    monkeypatch.setattr(
        MigrationV100, "_volume_total_bytes", staticmethod(lambda v: 5278470135 if "pre-upgrade" in v else 5278408695)
    )
    monkeypatch.setattr(MigrationV100, "_volume_file_diff", staticmethod(lambda *_a: ""))

    step._verify_volume_copy("mariadb-data", "mariadb-data-pre-upgrade-TS")


def _engine(volumes, top_level_volumes=None):
    return {"image": "mariadb:10.6", "volumes": volumes}, {"services": {"global-db": {}}, "volumes": top_level_volumes or {}}


def test_global_db_volume_uses_the_explicit_rename_name_over_the_compose_key(step, tmp_path):
    """Post-rename (1.0.0+), the compose KEY (`mariadb-data`) is not what docker calls the
    volume -- the rename gives it an explicit top-level `name:` (`fm-mariadb-data`) so the
    object survives the key change; using the key directly would talk to the wrong volume."""
    engine, top_level = _engine(["mariadb-data:/var/lib/mysql"], {"mariadb-data": {"name": "fm-mariadb-data"}})
    compose_path = tmp_path / "services" / "docker-compose.yml"
    compose_path.parent.mkdir(parents=True)
    cfm = MagicMock()
    cfm.compose_path = compose_path
    cfm.yml = top_level
    step.services_manager = MagicMock()
    step.services_manager.compose_file_manager = cfm

    assert step._global_db_volume(engine) == "fm-mariadb-data"


def test_global_db_volume_probes_project_prefixed_candidates_on_a_legacy_install(step, tmp_path, monkeypatch):
    """A legacy, pre-rename compose has no explicit `name:` at all; compose itself decided the
    on-daemon name, project-prefixed by default -- the same ambiguity `OLD_VOLUME_CANDIDATES`
    exists to cover."""
    engine, top_level = _engine(["fm-global-db-data:/var/lib/mysql"], {"fm-global-db-data": {}})
    compose_path = tmp_path / "services" / "docker-compose.yml"
    compose_path.parent.mkdir(parents=True)
    cfm = MagicMock()
    cfm.compose_path = compose_path
    cfm.yml = top_level
    step.services_manager = MagicMock()
    step.services_manager.compose_file_manager = cfm
    monkeypatch.setattr(step, "_volume_exists", lambda name: name == "services_fm-global-db-data")

    assert step._global_db_volume(engine) == "services_fm-global-db-data"


def test_global_db_volume_is_none_for_a_bind_mount(step, tmp_path):
    engine, top_level = _engine(["./mariadb/data:/var/lib/mysql"])
    compose_path = tmp_path / "services" / "docker-compose.yml"
    compose_path.parent.mkdir(parents=True)
    cfm = MagicMock()
    cfm.compose_path = compose_path
    cfm.yml = top_level
    step.services_manager = MagicMock()
    step.services_manager.compose_file_manager = cfm

    assert step._global_db_volume(engine) is None


class TestTheProbesParseRealCommandOutput:
    """Both probes read a LIST of stdout lines. Joining that list without a separator welds
    df's header onto its data row, so the free-space field reads the word "Available" and the
    migration dies with "invalid literal for int()". Every other test here replaces these two
    functions wholesale, which is exactly how that reached a live host.
    """

    def _output(self, *lines):
        return SimpleNamespace(stdout=list(lines))

    def test_free_space_is_read_from_dfs_data_row_not_its_header(self, step, monkeypatch):
        monkeypatch.setattr(
            migrate_mod,
            "run_command_with_exit_code",
            lambda *a, **k: self._output(
                "Filesystem           1024-blocks      Used Available Capacity Mounted on",
                "/dev/vda1              123456789  23456789  99000000      19% /data",
            ),
        )

        assert MigrationV100._volume_free_bytes() == 99000000 * 1024

    def test_a_volumes_size_is_the_first_field_of_dus_line(self, step, monkeypatch):
        monkeypatch.setattr(
            migrate_mod,
            "run_command_with_exit_code",
            lambda *a, **k: self._output("284368896\t/data"),
        )

        assert MigrationV100._volume_total_bytes("fm-mariadb-data") == 284368896


def test_the_free_bytes_probe_bounds_both_its_df_call_and_its_cleanup(step, monkeypatch):
    """`_volume_free_bytes` is called from the disk-watch loop every 2s while a volume backup
    copy writes; unbounded, a wedged daemon hangs the PROBE instead of the copy, silently
    stopping the floor check while bytes keep landing. Both the `df` call and the `docker
    volume rm` cleanup (the cleanup is swallowed on failure, but not on a HANG) must carry the
    bound, not just the first one.
    """
    calls = []
    monkeypatch.setattr(
        migrate_mod,
        "run_command_with_exit_code",
        lambda *a, **k: calls.append((a, k)) or SimpleNamespace(stdout=["Filesystem 1 Used Available % Mounted", "x 1 1 99000000 1% /d"]),
    )

    MigrationV100._volume_free_bytes()

    assert len(calls) == 2
    for _args, kwargs in calls:
        assert kwargs["timeout"] == migrate_mod.VOLUME_FREE_BYTES_PROBE_EXEC_TIMEOUT_SECONDS


def test_a_real_wedged_probe_subprocess_is_killed_within_its_bound():
    """Not mocked: a real `sleep 30` stands in for a daemon that never answers `docker run ...
    df`, run through the exact function `_volume_free_bytes` calls (`run_command_with_exit_code`,
    not `stream_command_output` directly) so the bound is proven on the real path, not just
    asserted as a passed kwarg a mock cannot see is missing.
    """
    from frappe_manager.docker.docker_exceptions import DockerException
    from frappe_manager.utils.docker import run_command_with_exit_code
    from frappe_manager.utils.subprocess import monotonic

    start = monotonic()
    with pytest.raises(DockerException):
        run_command_with_exit_code(["sleep", "30"], stream=False, timeout=1)
    elapsed = monotonic() - start

    assert elapsed < 10


def test_a_mismatch_is_returned_as_the_diff_not_raised_as_a_docker_error(monkeypatch):
    """`diff` exits 1 on a difference and the runner raises on ANY nonzero exit, so the one
    answer this function exists to return arrives as an exception. Unhandled, a genuinely short
    copy reported a raw docker failure instead of naming the file -- measured on a host against
    two real volumes, and unreachable before, while an aggregate total refused first."""
    from frappe_manager.docker import DockerException
    from frappe_manager.docker.subprocess_output import SubprocessOutput

    listing = ["< 200 ibdata1", "> 50 ibdata1"]

    def _raise(*_a, **_k):
        raise DockerException(["docker", "run"], SubprocessOutput(listing, [], listing, 1))

    monkeypatch.setattr(migrate_mod, "run_command_with_exit_code", _raise)

    assert MigrationV100._volume_file_diff("src", "dst") == "< 200 ibdata1\n> 50 ibdata1"
