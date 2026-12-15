"""
Defends the pre-migration global-services check inside ``MigrationOrchestrator``.

``execute_migrations()`` starts by making sure the global services stack is up. The
contract that check must honour:

1. A genuine services/docker/compose/filesystem failure is TOLERATED. The operator gets
   the exact same warning as always ("Warning: Could not verify/start global services...
   Try manually: fm services start", ``:warning:``), the cause is logged with its
   traceback, and the migration continues.
2. A programming error raised inside that block (AttributeError, TypeError, ImportError,
   KeyError) PROPAGATES. Relabelling it as a services problem would hide a real bug and
   send the operator to ``fm services start`` for something unrelated to services.
3. ``DatabaseServiceStartTimeout`` PROPAGATES too (B243), same as a programming error --
   every step that actually touches the engine later in the same run fails un-caught on
   that exact exception, so warning past it here only delays the same failure deeper into
   the run, after fm has already started acting on a half-migrated host.

Everything is driven through the public ``execute_migrations()`` entry point, and the
``ServicesManager`` boundary is stubbed, so no test can reach docker or the real
services directory.
"""

from contextlib import contextmanager
from unittest.mock import MagicMock, Mock, patch

import pytest
import typer
from ruamel.yaml import YAMLError

from frappe_manager.docker.compose_exceptions import ComposeSecretNotFoundError, ComposeServiceNotFound
from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.migration_manager.migration_orchestrator import MigrationOrchestrator
from frappe_manager.migration_manager.version import Version
from frappe_manager.services_manager.services_exceptions import (
    DatabaseServicePasswordNotFound,
    DatabaseServiceStartTimeout,
    ServicesComposeNotExist,
    ServicesNotCreated,
)

# What this defends is the CHANNEL and the recovery command, not the sentence: a tolerated
# services failure must warn, and must name what to run.
EXPECTED_IN_WARNING = "fmx services start"


def docker_failure() -> DockerException:
    """A DockerException shaped like a real `docker compose up` failure."""
    return DockerException(
        ["docker", "compose", "up", "-d"],
        SubprocessOutput(stdout=[], stderr=["cannot connect to the docker daemon"], combined=[], exit_code=1),
    )


def make_orchestrator(migrations=()):
    """An orchestrator whose executor is fully stubbed; nothing touches disk or docker."""
    executor = MagicMock()
    executor.output = MagicMock()
    executor.migrations = list(migrations)
    # Real Version, not a MagicMock: execute_migrations() now floors rollback_version
    # against it with min(), which needs an actual ordering.
    executor.current_version = Version("99.0.0")
    orchestrator = MigrationOrchestrator(executor)
    orchestrator.logger = Mock()
    return orchestrator


@contextmanager
def stub_services(**attrs):
    """Replace the ServicesManager the orchestrator imports lazily at call time.

    Defaults describe an installed-but-stopped services stack, so the check walks all
    the way to ``start_service()``.
    """
    with patch("frappe_manager.services_manager.services.ServicesManager") as services_cls:
        services = services_cls.return_value
        services.path.exists.return_value = True
        services.compose_file_manager.get_services_list.return_value = ["global-db"]
        services.is_service_running.return_value = False
        for name, value in attrs.items():
            setattr(services, name, value)
        yield services


def warning_calls(output):
    return [call for call in output.warning.call_args_list if call.args and EXPECTED_IN_WARNING in call.args[0]]


class TestToleratedServiceFailures:
    @pytest.mark.timeout(15)
    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(docker_failure(), id="DockerException"),
            pytest.param(ServicesNotCreated("could not create global services"), id="ServicesNotCreated"),
            pytest.param(ServicesComposeNotExist("no compose file"), id="ServicesComposeNotExist"),
            pytest.param(DatabaseServicePasswordNotFound("global-db"), id="DatabaseServicePasswordNotFound"),
            pytest.param(ComposeServiceNotFound("global-nginx-proxy"), id="ComposeServiceNotFound"),
            pytest.param(
                ComposeSecretNotFoundError("db_root_password", "services/docker-compose.yml"),
                id="ComposeSecretNotFound",
            ),
            pytest.param(YAMLError("compose file is not valid yaml"), id="YAMLError"),
            pytest.param(PermissionError(13, "Permission denied"), id="OSError"),
        ],
    )
    def test_service_failure_warns_and_migration_proceeds(self, failure):
        """Each tolerated failure produces the identical warning and does not abort."""
        orchestrator = make_orchestrator()

        with stub_services(start_service=Mock(side_effect=failure)) as services:
            assert orchestrator.execute_migrations() is True

        services.start_service.assert_called_once_with()

        matched = warning_calls(orchestrator.executor.output)
        assert len(matched) == 1
        # No emoji assertion: the warning channel draws its own marker.

    @pytest.mark.timeout(15)
    def test_tolerated_failure_is_logged_with_traceback(self):
        """The log keeps the original message AND the traceback of the real cause."""
        orchestrator = make_orchestrator()

        with stub_services(start_service=Mock(side_effect=docker_failure())):
            orchestrator.execute_migrations()

        orchestrator.logger.error.assert_called_once()
        logged = orchestrator.logger.error.call_args.args[0]
        assert logged.startswith("Failed to ensure global services are running: ")
        assert "Traceback (most recent call last)" in logged
        assert "DockerException" in logged
        # The frame that actually raised is identifiable from the log.
        assert "start_service" in logged.split("Traceback (most recent call last)", 1)[1]

    @pytest.mark.timeout(15)
    def test_warning_is_wrapped_in_temporary_stop(self):
        """The spinner is stopped around the warning and restored afterwards."""
        orchestrator = make_orchestrator()
        output = orchestrator.executor.output
        output.configure_mock(is_spinner_active=True, _current_text="Checking global services")

        with stub_services(start_service=Mock(side_effect=docker_failure())):
            orchestrator.execute_migrations()

        output.stop.assert_called()
        output.start.assert_called_with("Checking global services")

    @pytest.mark.timeout(15)
    def test_migration_still_runs_after_tolerated_failure(self):
        """A docker failure in the pre-check does not stop the migration loop."""
        migration = Mock()
        migration.version = Version("0.19.0")
        migration.get_rollback_version = Mock(return_value=Version("0.19.0"))

        orchestrator = make_orchestrator([migration])

        with stub_services(start_service=Mock(side_effect=docker_failure())):
            assert orchestrator.execute_migrations() is True

        migration.up.assert_called_once_with()
        assert len(warning_calls(orchestrator.executor.output)) == 1

    @pytest.mark.timeout(15)
    def test_uninitialized_services_failure_is_also_tolerated(self):
        """The 'services not initialized' branch warns and continues too."""
        orchestrator = make_orchestrator()

        with stub_services(entrypoint_checks=Mock(side_effect=ServicesNotCreated("cannot create"))) as services:
            services.path.exists.return_value = False
            assert orchestrator.execute_migrations() is True

        services.entrypoint_checks.assert_called_once_with(start=True)
        assert len(warning_calls(orchestrator.executor.output)) == 1


class TestDatabaseReadinessWait:
    @pytest.mark.timeout(15)
    def test_the_database_is_waited_on_before_the_bench_loop_ever_runs(self):
        """Pins the fix for the race: `start_service()` only marks mariadb's container
        running, it does not prove the server answers. `wait_for_database_services()` must
        run (and succeed) before the first bench migration -- whose basic_backup is the one
        that actually queries mariadb -- is allowed to start."""
        order = []
        migration = Mock()
        migration.version = Version("0.19.0")
        migration.get_rollback_version = Mock(return_value=Version("0.19.0"))
        migration.up = Mock(side_effect=lambda: order.append("migration.up"))

        orchestrator = make_orchestrator([migration])

        with stub_services(
            start_service=Mock(side_effect=lambda *a, **k: order.append("start_service")),
            wait_for_database_services=Mock(side_effect=lambda *a, **k: order.append("wait_for_database_services")),
        ):
            assert orchestrator.execute_migrations() is True

        assert order == ["start_service", "wait_for_database_services", "migration.up"]

    @pytest.mark.timeout(15)
    def test_the_freshly_created_path_also_waits_before_announcing_started(self):
        """The 'services not initialized yet' branch calls `entrypoint_checks(start=True)`
        directly rather than `start_service()`; it must get the same readiness wait."""
        order = []

        orchestrator = make_orchestrator()

        with stub_services(
            entrypoint_checks=Mock(side_effect=lambda **k: order.append("entrypoint_checks")),
            wait_for_database_services=Mock(side_effect=lambda *a, **k: order.append("wait_for_database_services")),
        ) as services:
            services.path.exists.return_value = False
            assert orchestrator.execute_migrations() is True

        assert order == ["entrypoint_checks", "wait_for_database_services"]


class TestDatabaseStartTimeoutPropagates:
    """B243: unlike every other entry in `tolerated_service_failures`, a mariadb that never
    answers within its own (now progress-aware) wait is not something to warn past -- see the
    module docstring and `_ensure_global_services_running`'s own."""

    @pytest.mark.timeout(15)
    def test_a_mariadb_that_never_answers_propagates_instead_of_being_tolerated(self):
        orchestrator = make_orchestrator()

        with (
            stub_services(
                wait_for_database_services=Mock(side_effect=DatabaseServiceStartTimeout(150, "mariadb")),
            ),
            pytest.raises(DatabaseServiceStartTimeout, match="DB failed to start, waited for 150s"),
        ):
            orchestrator.execute_migrations()

        assert warning_calls(orchestrator.executor.output) == []
        orchestrator.logger.error.assert_not_called()

    @pytest.mark.timeout(15)
    def test_a_mariadb_that_never_answers_aborts_before_any_migration_runs(self):
        migration = Mock()
        migration.version = Version("0.19.0")

        orchestrator = make_orchestrator([migration])

        with (
            stub_services(
                wait_for_database_services=Mock(side_effect=DatabaseServiceStartTimeout(150, "mariadb")),
            ),
            pytest.raises(DatabaseServiceStartTimeout),
        ):
            orchestrator.execute_migrations()

        migration.up.assert_not_called()


class TestProgrammingErrorsPropagate:
    @pytest.mark.timeout(15)
    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(AttributeError("'ServicesManager' object has no attribute 'start_service'"), id="Attribute"),
            pytest.param(TypeError("start_service() takes 1 positional argument but 2 were given"), id="Type"),
            pytest.param(ImportError("cannot import name 'MariaDBManager'"), id="Import"),
            pytest.param(KeyError("services"), id="Key"),
        ],
    )
    def test_programming_error_propagates_and_never_warns(self, failure):
        """A bug in our own code escapes instead of being reported as a services problem."""
        orchestrator = make_orchestrator()

        with (
            stub_services(start_service=Mock(side_effect=failure)),
            pytest.raises(type(failure)) as raised,
        ):
            orchestrator.execute_migrations()

        assert raised.value is failure
        assert warning_calls(orchestrator.executor.output) == []
        orchestrator.logger.error.assert_not_called()

    @pytest.mark.timeout(15)
    def test_programming_error_aborts_before_any_migration_runs(self):
        """execute_migrations() surfaces the bug rather than limping on."""
        migration = Mock()
        migration.version = Version("0.19.0")

        orchestrator = make_orchestrator([migration])
        boom = AttributeError("'NoneType' object has no attribute 'compose'")

        with (
            stub_services(is_service_running=Mock(side_effect=boom)),
            pytest.raises(AttributeError),
        ):
            orchestrator.execute_migrations()

        migration.up.assert_not_called()
        assert warning_calls(orchestrator.executor.output) == []


class TestParkedDatadirRefusalPropagates:
    """`start_service()` refuses outright (typer.Exit) while a migration rollback has mariadb's
    datadir parked (`ServicesManager._refuse_if_datadir_parked`). That refusal is not a services
    problem to warn past -- `typer.Exit` is deliberately absent from `tolerated_service_failures`,
    same as a programming error, so it reaches the caller instead of being swallowed here."""

    @pytest.mark.timeout(15)
    def test_the_refusal_propagates_and_never_warns(self, tmp_path):
        orchestrator = make_orchestrator()

        with (
            stub_services(start_service=Mock(side_effect=typer.Exit(1)), path=tmp_path),
            pytest.raises(typer.Exit),
        ):
            orchestrator.execute_migrations()

        assert warning_calls(orchestrator.executor.output) == []
        orchestrator.logger.error.assert_not_called()

    @pytest.mark.timeout(15)
    def test_the_refusal_aborts_before_any_migration_runs(self, tmp_path):
        migration = Mock()
        migration.version = Version("0.19.0")

        orchestrator = make_orchestrator([migration])

        with (
            stub_services(start_service=Mock(side_effect=typer.Exit(1)), path=tmp_path),
            pytest.raises(typer.Exit),
        ):
            orchestrator.execute_migrations()

        migration.up.assert_not_called()

    @pytest.mark.timeout(15)
    def test_the_real_refusal_message_is_displayed_not_swallowed(self, tmp_path):
        """The ServicesManager this precheck builds uses a SilentOutputHandler (so the ordinary
        happy path stays quiet), which means `_refuse_if_datadir_parked`'s own `display_error`
        call is recorded to fm.log only -- measured live: an unfixed caller sees exit 1 with
        NOTHING printed. The marker is re-read here and shown through the REAL output handler
        instead, so the operator learns why the migration stopped."""
        from frappe_manager.utils.datadir_park import write_marker

        write_marker(tmp_path, engine="mariadb", parked_to=tmp_path / "parked")
        orchestrator = make_orchestrator()

        with (
            stub_services(start_service=Mock(side_effect=typer.Exit(1)), path=tmp_path),
            pytest.raises(typer.Exit),
        ):
            orchestrator.execute_migrations()

        message = orchestrator.executor.output.display_error.call_args.args[0]
        assert "mariadb datadir is parked mid-rollback" in message
        assert str(tmp_path / "parked") in message
