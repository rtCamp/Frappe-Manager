"""A database failure names its cause, not the last component fmx touched.

Both pinned here were measured on a real 0.19.0 to 1.0.0 upgrade of a production host. A missing
destination directory surfaced as "DB export failed for db name <site>", which sent the operator
hunting grants for what was an Errcode 2; a stopped engine surfaced as "Failed to get list of all
databases". In both cases the honest sentence existed already and sat in fm.log, so the defect was
routing rather than diagnosis.
"""

from unittest.mock import MagicMock

import pytest

from frappe_manager.docker import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.services_manager.database_service_manager import MariaDBManager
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
