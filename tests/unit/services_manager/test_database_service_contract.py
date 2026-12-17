"""A database failure names its cause, not the last component fmx touched.

Both pinned here were measured on a real 0.19.0 to 1.0.0 upgrade of a production host. A missing
destination directory surfaced as "DB export failed for db name <site>", which sent the operator
hunting grants for what was an Errcode 2; a stopped engine surfaced as "Failed to get list of all
databases". In both cases the honest sentence existed already and sat in fm.log, so the defect was
routing rather than diagnosis.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from frappe_manager.docker import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.services_manager.database_service_manager import MariaDBManager, _ensure_writable_dir
from frappe_manager.services_manager.services_exceptions import DatabaseServiceException


def _manager() -> MagicMock:
    """A manager stub carrying only what the functions under test reach for, called unbound so the
    real method runs against it."""
    manager = MagicMock()
    manager.run_on_compose_service = "global-db"
    manager.database_server_info.host = "global-db"
    return manager


class TestAStoppedEngineSaysSo:
    def test_it_names_the_engine_and_the_command_that_starts_it(self):
        manager = _manager()
        manager.db_run_query.side_effect = DockerException(
            ["docker", "compose", "exec"],
            SubprocessOutput(stdout=[], stderr=["no such service"], combined=["no such service"], exit_code=1),
        )
        manager._is_service_running = MagicMock(return_value=False)

        with pytest.raises(DatabaseServiceException) as raised:
            MariaDBManager.get_all_databases(manager)

        assert "is not running" in str(raised.value)
        assert "fmx services start" in str(raised.value)

    def test_a_running_engine_still_reports_the_query(self):
        """The original message is correct when the engine IS up: then the query really is the
        subject, and replacing it would trade one wrong cause for another."""
        manager = _manager()
        manager.db_run_query.side_effect = DockerException(
            ["docker", "compose", "exec"],
            SubprocessOutput(stdout=[], stderr=["boom"], combined=["boom"], exit_code=1),
        )
        manager._is_service_running = MagicMock(return_value=True)

        with pytest.raises(DatabaseServiceException) as raised:
            MariaDBManager.get_all_databases(manager)

        assert "list of all databases" in str(raised.value)


class TestTheExportDestinationIsMade:
    """A dump's destination is fmx's to create, including the shapes a real bench has.

    A deployer-built bench points `workspace/frappe-bench/logs` at a directory through two
    symlinks. When that target is absent the path is a DANGLING SYMLINK: it exists, so
    `mkdir(exist_ok=True)` raises FileExistsError rather than succeeding, and all four benches on
    a real host failed with "[Errno 17] File exists" where a plainly missing path worked.
    """

    def test_a_missing_directory_is_created(self, tmp_path):
        destination = tmp_path / "logs" / "nested"

        _ensure_writable_dir(destination)

        assert destination.is_dir()

    def test_a_dangling_symlink_gets_its_target_created_not_replaced(self, tmp_path):
        target = tmp_path / "deployment-data" / "logs"
        link = tmp_path / "logs"
        link.symlink_to(target)
        assert link.is_symlink() and not link.exists()

        _ensure_writable_dir(link)

        assert target.is_dir()
        assert link.is_symlink(), "the link the deployer owns must survive, not be replaced by a directory"
        assert link.exists()

    def test_a_relative_dangling_symlink_resolves_against_its_own_directory(self, tmp_path):
        """A relative link target is relative to the LINK, not to the process working directory."""
        (tmp_path / "bench").mkdir()
        link = tmp_path / "bench" / "logs"
        link.symlink_to(Path("../deployment-data/logs"))

        _ensure_writable_dir(link)

        assert (tmp_path / "deployment-data" / "logs").is_dir()

    def test_an_existing_directory_is_untouched(self, tmp_path):
        destination = tmp_path / "already"
        destination.mkdir()
        (destination / "keep.txt").write_text("x")

        _ensure_writable_dir(destination)

        assert (destination / "keep.txt").exists()
