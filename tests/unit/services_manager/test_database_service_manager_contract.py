"""Characterization of the global-database manager: endpoint resolution and the exact SQL/argv it issues.

`database_service_manager.py` owns every credential and every statement fm sends to the shared
MariaDB server that all benches on the machine use. Two things can silently break every bench at
once:

1. **Endpoint resolution.** `DatabaseServerServiceInfo` decides *which* server a password travels
   to. `external` is the switch: False means "a compose service fm owns, exec the client into that
   container", True means "a DNS name fm does not own, run the client from the bench's frappe
   container instead". Getting that default wrong routes the mariadb root password at a foreign
   host, or tries to exec into a container that does not exist.
2. **Statement shape.** Every method here is a string-building function around a shell-out. Nothing
   in this file validates its own SQL, so the argv/SQL *is* the contract. These tests pin the exact
   strings and the exact collaborator calls; no query is ever executed.

Also pinned: every guard that refuses a destructive action (`db_export`/`db_import` on a missing
database, `remove_user`'s refusal to drop users other than the one named).

Docker and the filesystem are mocked at their seams. No test reaches a daemon, a network or a real
database.
"""

# SLF001: `_env`, `_is_service_running` and `_compose_exec_or_run` are exactly the routing
# decisions this module is being characterized for -- they have no public surface.
# S105/S106: every "password" here is a fixture string that never leaves the process.

import json
from pathlib import Path
from unittest import mock

import pytest
from pydantic import ValidationError

from frappe_manager.docker import DOCKER_LINE_NOISE
from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.services_manager.database_service_manager import (
    DB_PING_PROBE_TIMEOUT_SECONDS,
    DB_SHORT_QUERY_TIMEOUT_SECONDS,
    DDL_STATEMENT_COUNTERS,
    DatabaseServerServiceInfo,
    MariaDBManager,
)
from frappe_manager.services_manager.services_exceptions import (
    DatabaseServiceDBCreateFailed,
    DatabaseServiceDBExportFailed,
    DatabaseServiceDBImportFailed,
    DatabaseServiceDBNotFoundError,
    DatabaseServiceDBRemoveFailError,
    DatabaseServiceException,
    DatabaseServicePasswordNotFound,
    DatabaseServiceQueryAccessDenied,
    DatabaseServiceStartTimeout,
    DatabaseServiceUserRemoveFailError,
)
from frappe_manager.site_manager.exceptions import BenchException


def make_output(stdout=(), stderr=(), exit_code=0) -> SubprocessOutput:
    stdout = list(stdout)
    stderr = list(stderr)
    return SubprocessOutput(stdout=stdout, stderr=stderr, combined=stdout + stderr, exit_code=exit_code)


def docker_error(*, stdout=(), stderr=(), exit_code=1) -> DockerException:
    return DockerException(["docker", "compose", "exec"], make_output(stdout, stderr, exit_code))


def make_info(**overrides) -> DatabaseServerServiceInfo:
    fields: dict = {"host": "mariadb", "user": "root", "port": 3306, "password": "rootpw"}
    fields.update(overrides)
    return DatabaseServerServiceInfo(**fields)


def make_manager(
    info: DatabaseServerServiceInfo | None = None,
    *,
    running: bool = True,
    container_names: dict | None = None,
    bench_path: Path | None = None,
    **kwargs,
) -> MariaDBManager:
    """A MariaDBManager whose docker client and compose file are mocks.

    `running` drives `_is_service_running` through the real code path: the compose file reports a
    container name for the service and the docker client reports a matching status row.

    `bench_path`, when given, becomes the compose file's real directory on disk: `db_import`
    stages its dump under `<bench_path>/workspace/...`, a real filesystem write that a bare
    `MagicMock` `compose_path` cannot satisfy.
    """
    info = info or make_info()
    compose_file_manager = mock.MagicMock()
    if bench_path is not None:
        compose_file_manager.compose_path = bench_path / "docker-compose.yml"
    names = container_names if container_names is not None else {"mariadb": "fm-mariadb", "frappe": "fm-frappe"}
    compose_file_manager.get_container_names.return_value = names
    docker_client = mock.MagicMock()
    docker_client.compose.get_all_services_status.return_value = [
        {"Name": container, "Service": service, "State": "running" if running else "exited"}
        for service, container in names.items()
    ]
    return MariaDBManager(
        info,
        compose_file_manager,
        docker_client,
        output_handler=mock.MagicMock(),
        **kwargs,
    )


# --- DatabaseServerServiceInfo: the external switch ---


def test_an_endpoint_is_fm_owned_unless_it_is_explicitly_declared_external():
    """`external` defaults to False: an endpoint is a compose service fm owns until stated otherwise.

    Every caller that builds this object for the global db relies on the default. If it flipped,
    fm would treat its own container as a foreign host.
    """
    assert make_info().external is False
    assert make_info(external=True).external is True


def test_a_fm_owned_endpoint_runs_the_client_inside_the_database_container_itself():
    manager = make_manager(make_info(host="mariadb"))
    assert manager.run_on_compose_service == "mariadb"


def test_an_external_endpoint_runs_the_client_from_the_bench_frappe_container():
    """An external host is a DNS name, not a compose service: there is no container to exec into."""
    manager = make_manager(make_info(host="db.example.com", external=True))
    assert manager.run_on_compose_service == "frappe"


def test_an_explicit_run_on_compose_service_overrides_both_defaults():
    internal = make_manager(make_info(host="mariadb"), run_on_compose_service="frappe")
    assert internal.run_on_compose_service == "frappe"

    external = make_manager(make_info(host="db.example.com", external=True), run_on_compose_service="mariadb")
    assert external.run_on_compose_service == "mariadb"


def _compose_file_with(envs: dict, secret_text: str | None = None, tmp_path: Path | None = None):
    compose_file_manager = mock.MagicMock()
    compose_file_manager.get_envs.return_value = envs
    if secret_text is not None:
        assert tmp_path is not None
        secret = tmp_path / "db_root_password.txt"
        secret.write_text(secret_text)
        compose_file_manager.get_secret_file_path.return_value = secret
    return compose_file_manager


def test_compose_import_prefers_the_secret_file_over_an_inline_password(tmp_path):
    compose_file_manager = _compose_file_with(
        {"MYSQL_ROOT_PASSWORD_FILE": "/run/secrets/db_root_password", "MYSQL_ROOT_PASSWORD": "inline"},
        secret_text="from-secret-file",
        tmp_path=tmp_path,
    )

    info = DatabaseServerServiceInfo.import_from_compose_file("mariadb", compose_file_manager)

    assert info.password == "from-secret-file"
    compose_file_manager.get_secret_file_path.assert_called_once_with("db_root_password")
    compose_file_manager.get_envs.assert_called_once_with(container="mariadb")


def test_compose_import_falls_back_to_the_inline_root_password_env():
    compose_file_manager = _compose_file_with({"MYSQL_ROOT_PASSWORD": "inline-pw"})

    info = DatabaseServerServiceInfo.import_from_compose_file("mariadb", compose_file_manager)

    assert info.password == "inline-pw"
    compose_file_manager.get_secret_file_path.assert_not_called()


def test_compose_import_hardcodes_root_at_the_service_name_and_the_engine_port():
    """The root password can only ever travel to the compose service it was minted for.

    host is the compose service name and external is False, so this credential cannot be pointed
    at a foreign server by anything downstream.
    """
    compose_file_manager = _compose_file_with({"MYSQL_ROOT_PASSWORD": "inline-pw"})

    info = DatabaseServerServiceInfo.import_from_compose_file("mariadb", compose_file_manager)

    assert (info.user, info.host, info.port, info.external) == ("root", "mariadb", 3306, False)
    assert info.name is None


def test_compose_import_raises_when_no_password_env_is_present_and_asked_to():
    compose_file_manager = _compose_file_with({"MYSQL_DATABASE": "root"})

    with pytest.raises(DatabaseServicePasswordNotFound) as excinfo:
        DatabaseServerServiceInfo.import_from_compose_file("mariadb", compose_file_manager)

    assert excinfo.value.service_name == "mariadb"


def test_compose_import_without_raise_exception_still_refuses_to_build_a_passwordless_endpoint():
    """`raise_exception=False` suppresses only the friendly error; pydantic still rejects the model.

    Pinned as-is: there is no code path that yields an endpoint object with no password.
    """
    compose_file_manager = _compose_file_with({"MYSQL_DATABASE": "root"})

    with pytest.raises(ValidationError):
        DatabaseServerServiceInfo.import_from_compose_file("mariadb", compose_file_manager, raise_exception=False)


def _write_bench_configs(bench_path: Path, bench_name: str, site: dict | None, common: dict | None):
    sites = bench_path / "workspace" / "frappe-bench" / "sites"
    (sites / bench_name).mkdir(parents=True, exist_ok=True)
    if common is not None:
        (sites / "common_site_config.json").write_text(json.dumps(common))
    if site is not None:
        (sites / bench_name / "site_config.json").write_text(json.dumps(site))


def test_bench_import_lets_the_site_config_win_over_the_common_one(tmp_path):
    _write_bench_configs(
        tmp_path,
        "test.local",
        site={"db_host": "site-host", "db_port": 3399, "db_name": "sdb", "db_password": "sp"},
        common={"db_host": "common-host", "db_port": 3388},
    )

    info = DatabaseServerServiceInfo.import_from_bench("test.local", tmp_path)

    assert (info.host, info.port) == ("site-host", 3399)


def test_bench_import_falls_back_to_the_common_config_for_benches_created_before_the_cutover(tmp_path):
    _write_bench_configs(
        tmp_path,
        "test.local",
        site={"db_name": "sdb", "db_password": "sp"},
        common={"db_host": "common-host", "db_port": 3388},
    )

    info = DatabaseServerServiceInfo.import_from_bench("test.local", tmp_path)

    assert (info.host, info.port) == ("common-host", 3388)


def test_bench_import_uses_the_v16_db_user_key_when_present(tmp_path):
    _write_bench_configs(
        tmp_path,
        "test.local",
        site={"db_host": "h", "db_name": "sdb", "db_user": "distinct_user", "db_password": "sp"},
        common=None,
    )

    info = DatabaseServerServiceInfo.import_from_bench("test.local", tmp_path)

    assert info.user == "distinct_user"
    assert info.name == "sdb"


def test_bench_import_falls_back_to_the_schema_name_as_login_user_on_v15(tmp_path):
    _write_bench_configs(
        tmp_path,
        "test.local",
        site={"db_host": "h", "db_name": "sdb", "db_password": "sp"},
        common=None,
    )

    info = DatabaseServerServiceInfo.import_from_bench("test.local", tmp_path)

    assert info.user == "sdb"


def test_bench_import_defaults_the_port_to_the_engine_default(tmp_path):
    _write_bench_configs(
        tmp_path,
        "test.local",
        site={"db_host": "h", "db_name": "sdb", "db_password": "sp"},
        common=None,
    )

    assert DatabaseServerServiceInfo.import_from_bench("test.local", tmp_path).port == 3306


def test_bench_import_defaults_to_a_fm_owned_endpoint_but_honours_an_explicit_external_flag(tmp_path):
    _write_bench_configs(
        tmp_path,
        "test.local",
        site={"db_host": "h", "db_name": "sdb", "db_password": "sp"},
        common=None,
    )

    assert DatabaseServerServiceInfo.import_from_bench("test.local", tmp_path).external is False
    assert DatabaseServerServiceInfo.import_from_bench("test.local", tmp_path, external=True).external is True


def test_bench_import_refuses_a_site_with_no_site_config_and_names_the_file(tmp_path):
    """A site recorded in bench_config.toml with nothing on disk behind it. It used to come out of
    here as a three-field pydantic ValidationError naming the model, mid-deploy; the operator needs
    the site, the path and the repair."""
    _write_bench_configs(tmp_path, "test.local", site=None, common={"db_host": "h"})

    with pytest.raises(BenchException) as excinfo:
        DatabaseServerServiceInfo.import_from_bench("test.local", tmp_path)

    message = str(excinfo.value)
    assert "site_config.json" in message
    assert "fmx delete" in message


def test_bench_import_refuses_an_empty_site_config(tmp_path):
    """Present but carrying nothing: still no database to act on, and the message must not claim
    the file is missing when it is sitting right there."""
    _write_bench_configs(tmp_path, "test.local", site={}, common={"db_host": "h"})

    with pytest.raises(BenchException) as excinfo:
        DatabaseServerServiceInfo.import_from_bench("test.local", tmp_path)

    assert "does not exist" not in str(excinfo.value)


def test_bench_import_tolerates_an_empty_common_config_object(tmp_path):
    """A literally empty JSON object must not be read as `{"db_host": None}`."""
    _write_bench_configs(
        tmp_path,
        "test.local",
        site={"db_host": "site-host", "db_name": "sdb", "db_password": "sp"},
        common={},
    )

    info = DatabaseServerServiceInfo.import_from_bench("test.local", tmp_path)

    assert info.host == "site-host"


# --- MariaDBManager: client flags and env ---


def test_client_flags_carry_user_password_port_and_host_in_that_exact_order():
    manager = make_manager(make_info(host="mariadb", user="root", port=3306, password="s3cr3t"))

    assert manager.client_flags == "-u'root' -p's3cr3t' -P3306 -h'mariadb'"


def test_the_base_command_is_the_canonical_mariadb_client_not_a_legacy_mysql_symlink():
    """MariaDB 11.x images dropped the mysql/mysqladmin/mysqldump symlinks."""
    manager = make_manager()

    assert manager.base_command == f"/usr/bin/mariadb {manager.client_flags} "
    assert manager.base_query == "-e "


def test_no_option_file_env_is_emitted_for_the_global_database():
    """mariadb carries no TLS, so nothing should make the client read a my.cnf."""
    assert make_manager()._env is None


def test_a_mysql_home_is_emitted_as_the_env_that_makes_the_client_read_its_option_file():
    manager = make_manager(mysql_home="/opt/tls")

    assert manager._env == ["MYSQL_HOME=/opt/tls"]


# --- MariaDBManager: exec vs run ---


def test_a_running_service_is_recognised_by_matching_its_compose_container_name():
    manager = make_manager(running=True)

    assert manager._is_service_running("mariadb") is True


def test_a_stopped_service_is_reported_not_running():
    manager = make_manager(running=False)

    assert manager._is_service_running("mariadb") is False


def test_a_service_with_no_container_at_all_is_reported_not_running():
    manager = make_manager(container_names={"mariadb": "fm-mariadb"})

    assert manager._is_service_running("redis-cache") is False


def test_a_running_service_gets_a_compose_exec_carrying_the_command_and_env():
    manager = make_manager(running=True, mysql_home="/opt/tls")

    manager._compose_exec_or_run("SOME COMMAND", stream=False, user="frappe", rm=True)

    manager.docker_client.compose.exec.assert_called_once_with(
        "mariadb",
        command="SOME COMMAND",
        stream=False,
        env=["MYSQL_HOME=/opt/tls"],
        expected_failure=False,
        exec_timeout=None,
    )
    manager.docker_client.compose.run.assert_not_called()


def test_a_stopped_service_gets_a_compose_run_that_smuggles_the_command_in_as_the_entrypoint():
    """The run fallback overrides the image entrypoint rather than passing a command."""
    manager = make_manager(running=False)

    manager._compose_exec_or_run("SOME COMMAND", stream=False, user="frappe", rm=True, entrypoint="ignored")

    manager.docker_client.compose.run.assert_called_once_with(
        "mariadb",
        stream=False,
        user="frappe",
        rm=True,
        name=None,
        entrypoint="SOME COMMAND",
        env=None,
        expected_failure=False,
        exec_timeout=None,
    )
    manager.docker_client.compose.exec.assert_not_called()


def test_a_bounded_run_fallback_gets_a_name_a_killed_cli_can_be_cleaned_up_by():
    """`compose.run`'s own `--rm` is client-side cleanup tied to the CLI's own exit; SIGKILLing
    that CLI on `exec_timeout` leaves its container running and un-removed. A name is the only
    way `docker rm -f` can still reach it afterward, so a bounded run must always carry one."""
    manager = make_manager(running=False)

    manager._compose_exec_or_run("SOME COMMAND", rm=True, exec_timeout=DB_PING_PROBE_TIMEOUT_SECONDS)

    run_name = manager.docker_client.compose.run.call_args.kwargs["name"]
    assert run_name is not None
    assert run_name.startswith("fm-db-probe-")


def test_an_unbounded_run_fallback_gets_no_name():
    """Export/import stay unbounded on purpose; they are never at risk of a killed CLI leaving
    an orphan, so they pay no naming cost either."""
    manager = make_manager(running=False)

    manager._compose_exec_or_run("SOME COMMAND", rm=True)

    assert manager.docker_client.compose.run.call_args.kwargs["name"] is None


def test_the_ping_fallback_run_also_carries_a_name():
    manager = make_manager(running=False)
    manager.docker_client.compose.run.return_value = make_output(["mysqld is alive"])

    manager.is_db_running()

    run_name = manager.docker_client.compose.run.call_args.kwargs["name"]
    assert run_name is not None
    assert run_name.startswith("fm-db-probe-")

def test_a_stopped_frappe_service_run_fallback_goes_through_exec_entrypoint_with_no_user():
    """The external-DB case runs its client from the bench's own (stopped) frappe container.

    A raw `--entrypoint <command>` skips /entrypoint.sh's gosu/setpriv uid remap outright, so a
    name-based `--user frappe` resolves to the image's baked uid 1000, not the host's
    USERID/USERGROUP -- a PermissionError on the bind-mounted transit/backup path on any host
    whose user isn't uid 1000. Routing through /exec-entrypoint.sh instead keeps the remap and
    drops the user override entirely."""
    manager = make_manager(make_info(host="db.example.com", external=True), running=False)
    assert manager.run_on_compose_service == "frappe"

    manager._compose_exec_or_run("SOME COMMAND", stream=False, user="frappe", rm=True)

    manager.docker_client.compose.run.assert_called_once_with(
        "frappe",
        stream=False,
        rm=True,
        name=None,
        entrypoint="/exec-entrypoint.sh",
        command="SOME COMMAND",
        env=None,
        expected_failure=False,
        exec_timeout=None,
    )
    manager.docker_client.compose.exec.assert_not_called()


def test_a_captured_query_asks_for_machine_readable_output_and_returns_it_verbatim():
    manager = make_manager(running=True)
    expected = make_output(["row1"])
    manager.docker_client.compose.exec.return_value = expected

    result = manager.db_run_query("'SELECT 1;'", capture_output=True)

    assert result is expected
    sent = manager.docker_client.compose.exec.call_args.kwargs["command"]
    assert sent == f"/usr/bin/mariadb {manager.client_flags} --batch --skip-column-names -e 'SELECT 1;'"
    assert manager.docker_client.compose.exec.call_args.kwargs["stream"] is False
    manager.output.live_lines.assert_not_called()


def test_a_query_carries_the_short_query_exec_timeout_by_default():
    """`db_run_query`'s own callers -- create/drop a database, drop a user, list users or
    databases, the rollback ladder's `information_schema` verification -- are schema admin or a
    metadata SELECT. Unbounded, the per-attempt docker exec inside `retry_on_connection_refused`
    can hang forever against a crash-looping container, which the retry's own 30s deadline --
    checked only BETWEEN attempts -- can never recover from."""
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.return_value = make_output(["row1"])

    manager.db_run_query("'SELECT 1;'", capture_output=True)

    assert manager.docker_client.compose.exec.call_args.kwargs["exec_timeout"] == DB_SHORT_QUERY_TIMEOUT_SECONDS


def test_a_query_can_opt_out_of_the_short_bound_for_a_legitimately_long_one():
    """The rollback ladder's deepest rung loads a whole-engine dump through this same method,
    which can honestly run for a long time against a big engine -- the same reason
    `db_export`/`db_import` stay unbounded. An explicit `exec_timeout=None` must override the
    short-query default rather than being silently re-bounded."""
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.return_value = make_output([])

    manager.db_run_query("'source /tmp/dump.sql'", exec_timeout=None)

    assert manager.docker_client.compose.exec.call_args.kwargs["exec_timeout"] is None


def test_an_uncaptured_query_streams_and_is_rendered_through_the_docker_noise_filter():
    manager = make_manager(running=True)
    streamed = object()
    manager.docker_client.compose.exec.return_value = streamed

    assert manager.db_run_query("'SELECT 1;'") is None

    sent = manager.docker_client.compose.exec.call_args.kwargs["command"]
    assert sent == f"/usr/bin/mariadb {manager.client_flags} -e 'SELECT 1;'"
    assert manager.docker_client.compose.exec.call_args.kwargs["stream"] is True
    manager.output.live_lines.assert_called_once_with(streamed, line_filters=DOCKER_LINE_NOISE)


def test_a_docker_failure_is_translated_into_the_domain_exception_the_caller_supplied():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.side_effect = docker_error(stderr=["boom"])
    domain = DatabaseServiceException("mariadb", "translated")

    with pytest.raises(DatabaseServiceException) as excinfo:
        manager.db_run_query("'SELECT 1;'", on_failure=lambda: domain)

    assert excinfo.value is domain


def test_a_docker_failure_with_no_domain_exception_propagates_the_docker_error_unchanged():
    manager = make_manager(running=True)
    original = docker_error(stderr=["boom"])
    manager.docker_client.compose.exec.side_effect = original

    with pytest.raises(DockerException) as excinfo:
        manager.db_run_query("'SELECT 1;'")

    assert excinfo.value is original


# --- MariaDBManager: liveness ---


def test_liveness_is_decided_by_a_mariadb_admin_ping_reporting_mysqld_alive():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.return_value = make_output(["mysqld is alive"])

    assert manager.is_db_running() is True
    assert manager.docker_client.compose.exec.call_args.kwargs["command"] == (
        f"mariadb-admin {manager.client_flags} ping"
    )


def test_the_ping_itself_carries_a_subprocess_timeout_not_just_the_outer_retry_count():
    """`docker compose run`/`exec` has no timeout of its own: a crash-looping container that
    never answers hangs this call forever, which wait_till_db_start's attempt COUNT around it
    cannot recover from -- a hang is not a failure. Measured live: fmx hung 480s+ past the point
    a corrupted-datadir restore should have failed over to loading the dump."""
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.return_value = make_output(["mysqld is alive"])

    manager.is_db_running()

    assert manager.docker_client.compose.exec.call_args.kwargs["exec_timeout"] == DB_PING_PROBE_TIMEOUT_SECONDS


def test_a_ping_that_does_not_say_alive_is_not_liveness():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.return_value = make_output(["connection refused"])

    assert manager.is_db_running() is False


def test_a_docker_failure_during_ping_is_swallowed_as_not_running():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.side_effect = docker_error(stderr=["no such container"])

    assert manager.is_db_running() is False


@pytest.mark.timeout(15)
def test_waiting_for_the_database_returns_as_soon_as_a_ping_succeeds():
    manager = make_manager()
    with (
        mock.patch.object(MariaDBManager, "is_db_running", side_effect=[False, False, True]) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep") as sleep,
    ):
        assert manager.wait_till_db_start(interval=5, timeout=30) is True

    assert ping.call_count == 3
    assert sleep.call_args_list == [mock.call(5), mock.call(5)]


@pytest.mark.timeout(15)
def test_waiting_gives_up_after_timeout_attempts_and_reports_interval_times_timeout_seconds():
    """`timeout` is an attempt count, not seconds; the reported budget is interval * timeout."""
    manager = make_manager()
    with (
        mock.patch.object(MariaDBManager, "is_db_running", return_value=False) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep") as sleep,
        pytest.raises(DatabaseServiceStartTimeout) as excinfo,
    ):
        manager.wait_till_db_start(interval=2, timeout=4)

    assert ping.call_count == 4
    assert sleep.call_count == 4
    assert "8" in str(excinfo.value)
    assert excinfo.value.service_name == "mariadb"


@pytest.mark.timeout(15)
def test_a_climbing_restart_count_fails_fast_instead_of_exhausting_every_attempt():
    """M10: a corrupted datadir backup makes the restored engine crash on startup, and
    `restart: always` recreates it -- the container's own RestartCount climbs between polls,
    the one signal that tells "will never answer" apart from "still recovering, same
    container". This must fail right after the climb, not after all `timeout` attempts.
    """
    manager = make_manager()
    manager.docker_client.container_inspect.side_effect = [0, 1]  # baseline, then climbed
    with (
        mock.patch.object(MariaDBManager, "is_db_running", return_value=False) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep") as sleep,
        pytest.raises(DatabaseServiceStartTimeout) as excinfo,
    ):
        manager.wait_till_db_start(interval=5, timeout=30)

    assert ping.call_count == 1
    sleep.assert_not_called()
    assert "crash-looping" in str(excinfo.value)
    assert "5" in str(excinfo.value)  # interval * 1 attempt, not interval * timeout (150)


@pytest.mark.timeout(15)
def test_a_restart_count_that_stays_flat_does_not_fail_a_slow_but_healthy_start():
    """A server still replaying crash recovery inside the SAME container never restarts, so
    RestartCount never climbs however many attempts it takes -- the fast path must not cut that
    patience short."""
    manager = make_manager()
    manager.docker_client.container_inspect.return_value = 0
    with (
        mock.patch.object(MariaDBManager, "is_db_running", side_effect=[False, False, True]) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep") as sleep,
    ):
        assert manager.wait_till_db_start(interval=5, timeout=30) is True

    assert ping.call_count == 3
    assert sleep.call_count == 2


# --- MariaDBManager: recovery-extension bound (B243) ---


def recovery_log(pages: int | None = None, *, multi_batch: bool = False, scan_lsn: int | None = None) -> SubprocessOutput:
    """A `docker logs` tail carrying InnoDB's own recovery-progress line(s) -- the scan phase's
    (`scan_lsn`), the apply phase's (`pages`), neither, or -- a transitional tail -- both, oldest
    first, the same order a real `docker logs` would print them in. Every line is quoted
    verbatim (format, not content) from a real SIGKILL + restart on mariadb:11.8."""
    lines = []
    if scan_lsn is not None:
        lines.append(f"2026-12-07 21:29:13 0 [Note] InnoDB: Read redo log up to LSN={scan_lsn}")
    if pages is not None:
        line = (
            f"2026-12-07 19:53:40 0 [Note] InnoDB: To recover: LSN 4088885278/4361842160; {pages} pages"
            if multi_batch
            else f"2026-12-07 19:53:40 0 [Note] InnoDB: To recover: {pages} pages"
        )
        lines.append(line)
    if not lines:
        lines.append("2026-12-07 19:53:39 0 [Note] InnoDB: Starting crash recovery")
    return make_output(lines)


def test_the_page_count_regex_reads_both_single_and_multi_batch_log_shapes():
    from frappe_manager.services_manager.database_service_manager import _recovery_progress_marker

    manager = make_manager()
    manager.docker_client.compose.logs.return_value = recovery_log(pages=51753)
    assert _recovery_progress_marker(manager.docker_client, "mariadb") == ("pages", 51753)

    manager.docker_client.compose.logs.return_value = recovery_log(pages=106137, multi_batch=True)
    assert _recovery_progress_marker(manager.docker_client, "mariadb") == ("pages", 106137)


def test_the_scan_lsn_regex_reads_the_real_quoted_line():
    """"Read redo log up to LSN=134259708" -- quoted verbatim, test-host-2, a throttled real
    SIGKILL + restart whose scan phase alone ran past the old fixed 150s budget."""
    from frappe_manager.services_manager.database_service_manager import _recovery_progress_marker

    manager = make_manager()
    manager.docker_client.compose.logs.return_value = make_output(
        ["2026-12-07 21:31:05 0 [Note] InnoDB: Read redo log up to LSN=134259708"]
    )
    assert _recovery_progress_marker(manager.docker_client, "mariadb") == ("scan", 134259708)


def test_the_marker_is_the_last_match_when_a_tail_holds_more_than_one_reading():
    from frappe_manager.services_manager.database_service_manager import _recovery_progress_marker

    manager = make_manager()
    manager.docker_client.compose.logs.return_value = make_output(
        [
            "2026-12-07 21:30:49 0 [Note] InnoDB: Read redo log up to LSN=117482996",
            "2026-12-07 21:31:05 0 [Note] InnoDB: Read redo log up to LSN=134259708",
        ]
    )
    assert _recovery_progress_marker(manager.docker_client, "mariadb") == ("scan", 134259708)

    manager.docker_client.compose.logs.return_value = make_output(
        [
            "2026-12-07 20:01:57 0 [Note] InnoDB: To recover: LSN 4088885278/4361842160; 106137 pages",
            "2026-12-07 20:02:01 0 [Note] InnoDB: To recover: 17811 pages",
        ]
    )
    assert _recovery_progress_marker(manager.docker_client, "mariadb") == ("pages", 17811)


def test_a_transitional_tail_reads_the_apply_phase_once_it_starts():
    """The scan's last line and the apply phase's first can share one tail; the apply line is
    the current state and must win, not the scan line that merely happens to sort first."""
    from frappe_manager.services_manager.database_service_manager import _recovery_progress_marker

    manager = make_manager()
    manager.docker_client.compose.logs.return_value = make_output(
        [
            "2026-12-07 21:31:05 0 [Note] InnoDB: Read redo log up to LSN=545000000",
            "2026-12-07 21:31:06 0 [Note] InnoDB: End of log at LSN=545000001",
            "2026-12-07 21:31:06 0 [Note] InnoDB: To recover: 9000 pages",
        ]
    )
    assert _recovery_progress_marker(manager.docker_client, "mariadb") == ("pages", 9000)


def test_no_recovery_line_or_an_unreadable_log_reads_as_no_signal():
    from frappe_manager.services_manager.database_service_manager import _recovery_progress_marker

    manager = make_manager()
    manager.docker_client.compose.logs.return_value = recovery_log()
    assert _recovery_progress_marker(manager.docker_client, "mariadb") is None

    manager.docker_client.compose.logs.side_effect = DockerException(["docker", "compose", "logs"], make_output())
    assert _recovery_progress_marker(manager.docker_client, "mariadb") is None


@pytest.mark.timeout(15)
def test_a_log_with_no_recovery_signal_earns_no_extension_past_the_base_budget():
    """No `_recovery_progress_marker` reading means no proof of progress: the wait must give up
    at exactly interval * timeout, same as before this existed."""
    manager = make_manager()
    manager.docker_client.container_inspect.return_value = 0
    manager.docker_client.compose.logs.return_value = recovery_log()
    with (
        mock.patch.object(MariaDBManager, "is_db_running", return_value=False) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep"),
        pytest.raises(DatabaseServiceStartTimeout) as excinfo,
    ):
        manager.wait_till_db_start(interval=2, timeout=4)
    assert ping.call_count == 4
    assert "8" in str(excinfo.value)


@pytest.mark.timeout(15)
def test_a_shrinking_recovery_page_count_earns_one_more_attempt_per_reading():
    """Each strictly-smaller reading is fresh, external proof of forward progress and earns
    exactly one more attempt; the engine answers on an attempt the old fixed budget never
    reached."""
    manager = make_manager()
    manager.docker_client.container_inspect.return_value = 0
    manager.docker_client.compose.logs.side_effect = [
        recovery_log(pages=300),  # None -> 300: progress, +1 attempt (5 total)
        recovery_log(pages=150),  # 300 -> 150: progress, +1 attempt (6 total)
        recovery_log(pages=50),  # 150 -> 50: progress, +1 attempt (7 total)
    ]
    # 4 base attempts all fail, then the 3 extended ones; the server answers on the 7th.
    answers = [False] * 6 + [True]
    with (
        mock.patch.object(MariaDBManager, "is_db_running", side_effect=answers) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep"),
    ):
        assert manager.wait_till_db_start(interval=2, timeout=4) is True
    assert ping.call_count == 7


@pytest.mark.timeout(15)
def test_a_climbing_scan_lsn_earns_one_more_attempt_per_reading():
    """B243 (live-measurement follow-up): the scan phase can itself run past the base budget on
    a large redo backlog, printing no page count at all while it does -- a bound that only
    watched the apply phase's "To recover" line earned ZERO extension for the whole scan,
    reproducing the exact spurious timeout this exists to close (measured live, test-host-2: a
    throttled restart sat in the scan phase alone past 150s). A climbing scan LSN is the same
    shape of evidence in the other direction and must earn patience the same way."""
    manager = make_manager()
    manager.docker_client.container_inspect.return_value = 0
    manager.docker_client.compose.logs.side_effect = [
        recovery_log(scan_lsn=16822755),  # None -> climbing: progress, +1 attempt (5 total)
        recovery_log(scan_lsn=33599457),  # bigger: progress, +1 attempt (6 total)
        recovery_log(scan_lsn=50376171),  # bigger: progress, +1 attempt (7 total)
    ]
    answers = [False] * 6 + [True]
    with (
        mock.patch.object(MariaDBManager, "is_db_running", side_effect=answers) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep"),
    ):
        assert manager.wait_till_db_start(interval=2, timeout=4) is True
    assert ping.call_count == 7


@pytest.mark.timeout(15)
def test_a_bigger_backlog_yields_more_patience_than_a_smaller_one():
    """Pins the derivation directly: more DISTINCT shrinking readings (a bigger real backlog)
    earns strictly more extra attempts than fewer readings (a smaller one) -- size is read from
    the engine's own progress, not guessed from a fixed number."""

    def attempts_granted(page_counts: list[int]) -> int:
        manager = make_manager()
        manager.docker_client.container_inspect.return_value = 0
        manager.docker_client.compose.logs.side_effect = [recovery_log(pages=p) for p in page_counts]
        answers = [False] * (4 + len(page_counts) - 1) + [True]
        with (
            mock.patch.object(MariaDBManager, "is_db_running", side_effect=answers),
            mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep"),
        ):
            assert manager.wait_till_db_start(interval=2, timeout=4) is True
        return len(page_counts)

    small = attempts_granted([300, 150])
    big = attempts_granted([3000, 1500, 750, 375, 180])
    assert big > small


@pytest.mark.timeout(15)
def test_a_flat_recovery_page_count_earns_no_further_extension():
    """Two readings of the SAME count is not progress -- recovery finishing one batch and then
    going quiet (or truly stalling) must not be read as "keep waiting forever"."""
    manager = make_manager()
    manager.docker_client.container_inspect.return_value = 0
    manager.docker_client.compose.logs.side_effect = [
        recovery_log(pages=300),  # None -> 300: progress, +1 attempt (5 total)
        recovery_log(pages=300),  # 300 -> 300: no progress, no further attempt
    ]
    with (
        mock.patch.object(MariaDBManager, "is_db_running", return_value=False) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep"),
        pytest.raises(DatabaseServiceStartTimeout) as excinfo,
    ):
        manager.wait_till_db_start(interval=2, timeout=4)
    assert ping.call_count == 5
    assert "10" in str(excinfo.value)  # interval=2 * 5 attempts, not an unbounded wait


@pytest.mark.timeout(15)
def test_a_flat_scan_lsn_earns_no_further_extension():
    """The symmetric case for the scan phase: the SAME LSN twice (a poll landing between two
    ~16s-apart log lines) is not progress either."""
    manager = make_manager()
    manager.docker_client.container_inspect.return_value = 0
    manager.docker_client.compose.logs.side_effect = [
        recovery_log(scan_lsn=16822755),  # None -> climbing: progress, +1 attempt (5 total)
        recovery_log(scan_lsn=16822755),  # same: no progress, no further attempt
    ]
    with (
        mock.patch.object(MariaDBManager, "is_db_running", return_value=False) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep"),
        pytest.raises(DatabaseServiceStartTimeout) as excinfo,
    ):
        manager.wait_till_db_start(interval=2, timeout=4)
    assert ping.call_count == 5
    assert "10" in str(excinfo.value)


@pytest.mark.timeout(15)
def test_a_phase_transition_from_scan_to_apply_counts_as_progress():
    """Finishing the scan and starting the apply phase is real progress even though the two
    readings share no comparable value -- the kind changing at all is the signal, not a number
    moving within one kind."""
    manager = make_manager()
    manager.docker_client.container_inspect.return_value = 0
    manager.docker_client.compose.logs.side_effect = [
        recovery_log(scan_lsn=134259708),  # None -> scan: progress, +1 attempt (5 total)
        recovery_log(pages=9000),  # scan -> pages: a phase transition, progress, +1 (6 total)
    ]
    answers = [False] * 5 + [True]
    with (
        mock.patch.object(MariaDBManager, "is_db_running", side_effect=answers) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep"),
    ):
        assert manager.wait_till_db_start(interval=2, timeout=4) is True
    assert ping.call_count == 6


@pytest.mark.timeout(15)
def test_a_crash_loop_fails_fast_even_while_logs_report_shrinking_recovery_progress():
    """A climbing RestartCount means the container was recreated -- proof the recovery this log
    line describes never actually finished in THAT container. It must win over a shrinking page
    count, not be second-guessed by it."""
    manager = make_manager()
    manager.docker_client.container_inspect.side_effect = [0, 1]  # baseline, then climbed
    manager.docker_client.compose.logs.return_value = recovery_log(pages=300)
    with (
        mock.patch.object(MariaDBManager, "is_db_running", return_value=False) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep") as sleep,
        pytest.raises(DatabaseServiceStartTimeout) as excinfo,
    ):
        manager.wait_till_db_start(interval=5, timeout=30)
    assert ping.call_count == 1
    sleep.assert_not_called()
    assert "crash-looping" in str(excinfo.value)
    manager.docker_client.compose.logs.assert_not_called()


@pytest.mark.timeout(15)
def test_a_crash_loop_fails_fast_even_while_logs_report_a_climbing_scan_lsn():
    """Symmetric to the apply-phase case above: a crash loop during the SCAN phase must not be
    masked by a log that looks like real progress either."""
    manager = make_manager()
    manager.docker_client.container_inspect.side_effect = [0, 1]  # baseline, then climbed
    manager.docker_client.compose.logs.return_value = recovery_log(scan_lsn=16822755)
    with (
        mock.patch.object(MariaDBManager, "is_db_running", return_value=False) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep") as sleep,
        pytest.raises(DatabaseServiceStartTimeout) as excinfo,
    ):
        manager.wait_till_db_start(interval=5, timeout=30)
    assert ping.call_count == 1
    sleep.assert_not_called()
    assert "crash-looping" in str(excinfo.value)
    manager.docker_client.compose.logs.assert_not_called()


@pytest.mark.timeout(15)
def test_the_extension_is_capped_even_against_an_endless_run_of_fabricated_progress():
    from frappe_manager.services_manager.database_service_manager import DB_RECOVERY_EXTENSION_CAP_SECONDS

    manager = make_manager()
    manager.docker_client.container_inspect.return_value = 0
    manager.docker_client.compose.logs.side_effect = (recovery_log(pages=p) for p in range(10**9, 0, -1))
    with (
        mock.patch.object(MariaDBManager, "is_db_running", return_value=False) as ping,
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep"),
        pytest.raises(DatabaseServiceStartTimeout) as excinfo,
    ):
        manager.wait_till_db_start(interval=5, timeout=4)
    total_timeout = 4 * 5 + DB_RECOVERY_EXTENSION_CAP_SECONDS
    assert str(total_timeout) in str(excinfo.value)
    assert ping.call_count == total_timeout // 5


def test_the_disproven_data_scaling_premise_is_not_reintroduced():
    """B243: `MARIADB_AUTO_UPGRADE` does not scale with user data (measured: a cross-version
    restart with 10 populated user databases ran `--upgrade-system-tables` over the ~26 fixed
    `mysql.*` tables in ~30ms, skipping every user table). A datadir-size-proportional bound was
    built on the opposite (false) premise and dropped; this guards against it quietly coming
    back once nobody remembers why it was wrong."""
    import frappe_manager.services_manager.database_service_manager as dbm

    assert not hasattr(dbm, "DB_RECOVERY_EXTENSION_SECONDS_PER_GIB")
    assert not hasattr(dbm, "_mariadb_datadir_bytes")
    assert not hasattr(dbm, "_recovery_extension_attempts")
    assert not hasattr(dbm, "_recovery_pages_remaining")  # renamed to _recovery_progress_marker


# --- MariaDBManager: users ---


def test_the_user_list_is_parsed_from_tab_separated_batch_output():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.return_value = make_output(["root\tlocalhost", "admin\t%"])

    assert manager.get_db_users() == {"root": "localhost", "admin": "%"}
    assert "-e 'SELECT User, Host FROM mysql.user;'" in manager.docker_client.compose.exec.call_args.kwargs["command"]


def test_a_user_that_is_absent_from_the_user_list_does_not_exist():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.return_value = make_output(["root\tlocalhost"])

    assert manager.check_user_exists("admin") is False


def test_a_user_present_under_any_host_exists_when_no_host_is_demanded():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.return_value = make_output(["admin\tlocalhost"])

    assert manager.check_user_exists("admin") is True


def test_a_user_present_under_a_different_host_does_not_satisfy_a_host_specific_check():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.return_value = make_output(["admin\tlocalhost"])

    assert manager.check_user_exists("admin", "%") is False
    assert manager.check_user_exists("admin", "localhost") is True


def test_removing_a_user_drops_exactly_the_named_user_at_the_named_host():
    manager = make_manager(running=True)
    with mock.patch.object(MariaDBManager, "db_run_query") as query:
        manager.remove_user("bench_user", "localhost")

    assert query.call_args.args[0] == "'DROP USER `bench_user`@`localhost`;'"
    assert isinstance(query.call_args.kwargs["on_failure"](), DatabaseServiceUserRemoveFailError)


def test_removing_a_user_from_all_hosts_never_touches_a_differently_named_user():
    """`remove_all_host` enumerates the whole server, so the name filter is the only guard."""
    manager = make_manager(running=True)
    users = {"bench_user": "localhost", "root": "%", "other": "%"}
    with (
        mock.patch.object(MariaDBManager, "get_db_users", return_value=users),
        mock.patch.object(MariaDBManager, "db_run_query") as query,
    ):
        manager.remove_user("bench_user", remove_all_host=True)

    assert [call.args[0] for call in query.call_args_list] == ["'DROP USER `bench_user`@`localhost`;'"]


# --- MariaDBManager: databases ---


def test_listing_databases_returns_the_captured_rows():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.return_value = make_output(["mysql", "bench_db"])

    assert manager.get_all_databases() == ["mysql", "bench_db"]
    assert "-e 'SHOW DATABASES;'" in manager.docker_client.compose.exec.call_args.kwargs["command"]


def test_an_access_denied_listing_is_reported_as_an_access_problem_not_a_generic_failure():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.side_effect = docker_error(stderr=["ERROR 1045: Access denied for user"])

    with pytest.raises(DatabaseServiceQueryAccessDenied):
        manager.get_all_databases()


def test_any_other_listing_failure_is_reported_as_a_generic_database_service_error():
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.side_effect = docker_error(stderr=["connection refused"])

    with pytest.raises(DatabaseServiceException) as excinfo:
        manager.get_all_databases()

    assert not isinstance(excinfo.value, DatabaseServiceQueryAccessDenied)
    assert "Failed to get list of all databases." in str(excinfo.value)


def test_database_existence_is_decided_by_membership_in_the_listing():
    manager = make_manager(running=True)
    with mock.patch.object(MariaDBManager, "get_all_databases", return_value=["mysql", "bench_db"]):
        assert manager.check_db_exists("bench_db") is True
        assert manager.check_db_exists("missing_db") is False


def test_creating_a_database_is_idempotent_by_statement():
    manager = make_manager(running=True)
    with mock.patch.object(MariaDBManager, "db_run_query") as query:
        manager.db_create("bench_db")

    # Pinned verbatim, including the trailing semicolon sitting OUTSIDE the closing quote.
    assert query.call_args.args[0] == "'CREATE DATABASE IF NOT EXISTS `bench_db`';"
    assert isinstance(query.call_args.kwargs["on_failure"](), DatabaseServiceDBCreateFailed)


def test_dropping_a_database_names_exactly_one_schema():
    manager = make_manager(running=True)
    with mock.patch.object(MariaDBManager, "db_run_query") as query:
        manager.remove_db("bench_db")

    assert query.call_args.args[0] == "'DROP DATABASE `bench_db`;'"
    assert isinstance(query.call_args.kwargs["on_failure"](), DatabaseServiceDBRemoveFailError)


# --- MariaDBManager: export and import ---


def test_exporting_a_missing_database_is_refused_before_any_docker_call(tmp_path):
    manager = make_manager(running=True)
    with (
        mock.patch.object(MariaDBManager, "check_db_exists", return_value=False),
        pytest.raises(DatabaseServiceDBNotFoundError),
    ):
        manager.db_export("bench_db", tmp_path / "dump.sql")

    manager.docker_client.compose.exec.assert_not_called()
    manager.docker_client.compose.run.assert_not_called()


def test_exporting_one_database_dumps_it_to_an_absolute_result_file(tmp_path):
    """Carries the same single-transaction/routines/events flags as db_export_all, per schema.

    `db_export` now brackets the dump with two DDL-counter queries of its own (see
    `DDL_STATEMENT_COUNTERS`), so the dump command is the SECOND of three exec calls, not the last.
    """
    manager = make_manager(running=True)
    target = tmp_path / "dump.sql"
    with mock.patch.object(MariaDBManager, "check_db_exists", return_value=True):
        manager.db_export("bench_db", target)

    assert manager.docker_client.compose.exec.call_args_list[1].kwargs["command"] == (
        f"mariadb-dump {manager.client_flags} bench_db "
        "--single-transaction --quick --routines --events --triggers "
        f"--result-file={target.absolute()}"
    )


def test_exporting_an_external_database_still_carries_the_consistent_snapshot_flags(tmp_path):
    """LOCK TABLES is commonly denied on a managed external server; --single-transaction needs none."""
    manager = make_manager(make_info(host="db.example.com", external=True), running=True)
    target = tmp_path / "dump.sql"
    with mock.patch.object(MariaDBManager, "check_db_exists", return_value=True):
        manager.db_export("bench_db", target)

    assert manager.docker_client.compose.exec.call_args_list[1].kwargs["command"] == (
        f"mariadb-dump {manager.client_flags} bench_db "
        "--single-transaction --quick --routines --events --triggers "
        f"--result-file={target.absolute()}"
    )


def test_a_failed_export_is_reported_as_an_export_failure(tmp_path):
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.side_effect = docker_error(stderr=["nope"])
    with (
        mock.patch.object(MariaDBManager, "check_db_exists", return_value=True),
        pytest.raises(DatabaseServiceDBExportFailed),
    ):
        manager.db_export("bench_db", tmp_path / "dump.sql")


def test_an_engine_wide_export_includes_the_grant_tables_and_a_consistent_snapshot(tmp_path):
    """Without --all-databases the mysql schema is missing and a restore comes back with no users."""
    manager = make_manager(running=True)
    target = tmp_path / "all.sql"

    manager.db_export_all(target)

    assert manager.docker_client.compose.exec.call_args_list[1].kwargs["command"] == (
        f"mariadb-dump {manager.client_flags} "
        "--all-databases --single-transaction --quick --routines --events --triggers "
        f"--flush-privileges --result-file={target.absolute()}"
    )


def test_an_engine_wide_export_flushes_privileges_so_a_restored_server_can_authenticate(tmp_path):
    """MariaDB loads grant tables into memory only at startup or on FLUSH PRIVILEGES: a dump
    `source`d into a fresh server restores every user row to disk while the running server keeps
    serving the fresh-init privilege set, so every site's login fails (measured: case M10, a
    restored bench served 500 for 240s and never recovered). --flush-privileges bakes a trailing
    FLUSH PRIVILEGES statement into the dump FILE itself, so it fires inside whichever session
    loads it -- fmx's restore rung or an operator's hand restore from RESTORE.txt alike."""
    manager = make_manager(running=True)

    manager.db_export_all(tmp_path / "all.sql")

    assert "--flush-privileges" in manager.docker_client.compose.exec.call_args_list[1].kwargs["command"]


def test_a_failed_engine_wide_export_names_all_databases_as_the_subject(tmp_path):
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.side_effect = docker_error(stderr=["nope"])

    with pytest.raises(DatabaseServiceDBExportFailed) as excinfo:
        manager.db_export_all(tmp_path / "all.sql")

    assert "--all-databases" in str(excinfo.value)


def _counters_output(**overrides: int) -> SubprocessOutput:
    """A `SHOW GLOBAL STATUS`-shaped response for `DDL_STATEMENT_COUNTERS`, all zero unless
    `overrides` names one by its counter name."""
    values = dict.fromkeys(DDL_STATEMENT_COUNTERS, 0)
    values.update(overrides)
    return make_output(stdout=[f"{name}\t{value}" for name, value in values.items()])


def test_a_clean_export_reports_no_ddl_activity(tmp_path):
    """Both counter snapshots agree -- nothing in `DDL_STATEMENT_COUNTERS` moved during the dump,
    the most `db_export` can ever honestly attest to about its own `--single-transaction`
    snapshot."""
    manager = make_manager(running=True)
    target = tmp_path / "dump.sql"
    counters = _counters_output(Com_alter_table=3)
    manager.docker_client.compose.exec.side_effect = [counters, make_output(), counters]

    with mock.patch.object(MariaDBManager, "check_db_exists", return_value=True):
        result = manager.db_export("bench_db", target)

    assert result == {}


def test_ddl_activity_during_the_dump_is_recorded_and_warned_about(tmp_path):
    """A statement `DDL_STATEMENT_COUNTERS` names as unsafe ran somewhere on the server while the
    dump was in flight: the one case mariadb-dump's own exit code cannot see."""
    manager = make_manager(running=True)
    manager.logger = mock.MagicMock()
    target = tmp_path / "dump.sql"
    before = _counters_output(Com_alter_table=3)
    after = _counters_output(Com_alter_table=4)
    manager.docker_client.compose.exec.side_effect = [before, make_output(), after]

    with mock.patch.object(MariaDBManager, "check_db_exists", return_value=True):
        result = manager.db_export("bench_db", target)

    assert result == {"Com_alter_table": 1}
    manager.logger.warning.assert_called_once()


def test_unreadable_ddl_counters_return_none_without_blocking_the_dump(tmp_path):
    """A stricter external server (or a mid-dump hiccup) refusing the counter query must not
    retry, delay or fail the dump itself -- it is a nice-to-have, never a gate."""
    manager = make_manager(running=True)
    target = tmp_path / "dump.sql"
    manager.docker_client.compose.exec.side_effect = [docker_error(stderr=["access denied"]), make_output()]

    with mock.patch.object(MariaDBManager, "check_db_exists", return_value=True):
        result = manager.db_export("bench_db", target)

    assert result is None
    # the "before" snapshot failed, so the "after" one is never even attempted: dump + one counter query.
    assert manager.docker_client.compose.exec.call_count == 2


def test_an_engine_wide_export_also_reports_ddl_activity_observed_during_it(tmp_path):
    """Same mechanism as `db_export`, pinned separately because `db_export_all` builds its own
    command string and is the rollback ladder's last rung -- the one dump this matters most for."""
    manager = make_manager(running=True)
    before = _counters_output(Com_truncate=1)
    after = _counters_output(Com_truncate=2)
    manager.docker_client.compose.exec.side_effect = [before, make_output(), after]

    result = manager.db_export_all(tmp_path / "all.sql")

    assert result == {"Com_truncate": 1}


def test_importing_into_a_missing_database_is_refused_before_anything_is_staged(tmp_path):
    bench_path = tmp_path / "bench"
    manager = make_manager(running=True, bench_path=bench_path)
    dump = tmp_path / "dump.sql"
    dump.write_text("-- sql")
    with (
        mock.patch.object(MariaDBManager, "check_db_exists", return_value=False),
        pytest.raises(DatabaseServiceDBNotFoundError),
    ):
        manager.db_import("bench_db", dump)

    manager.docker_client.compose.exec.assert_not_called()
    assert not (bench_path / "workspace").exists()


def test_forcing_an_import_creates_the_missing_database_first(tmp_path):
    bench_path = tmp_path / "bench"
    manager = make_manager(running=True, bench_path=bench_path)
    dump = tmp_path / "dump.sql"
    dump.write_text("-- sql")
    with (
        mock.patch.object(MariaDBManager, "check_db_exists", return_value=False),
        mock.patch.object(MariaDBManager, "db_create") as create,
    ):
        manager.db_import("bench_db", dump, force=True)

    create.assert_called_once_with("bench_db")


def test_an_import_stages_the_dump_under_the_transit_dir_then_sources_it_and_cleans_up(tmp_path):
    bench_path = tmp_path / "bench"
    manager = make_manager(running=True, bench_path=bench_path)
    dump = tmp_path / "dump.sql"
    dump.write_text("-- sql")

    # `compose cp` into a stopped service's container never reaches the brand-new container
    # `compose run` starts for the import, so the sourced path is checked for real, while the
    # exec is in flight, rather than from a recorded call arg.
    seen: dict = {}

    def exec_side_effect(*_args, **kwargs):
        command = kwargs["command"]
        container_path = command.split("source ")[1].rstrip("'")
        host_path = bench_path / "workspace" / Path(container_path).relative_to("/workspace")
        seen["command"] = command
        seen["existed_during_exec"] = host_path.exists()
        seen["content_during_exec"] = host_path.read_text() if host_path.exists() else None
        seen["host_path"] = host_path
        return make_output()

    manager.docker_client.compose.exec.side_effect = exec_side_effect

    with mock.patch.object(MariaDBManager, "check_db_exists", return_value=True):
        manager.db_import("bench_db", dump)

    manager.docker_client.compose.cp.assert_not_called()
    assert seen["existed_during_exec"] is True
    assert seen["content_during_exec"] == "-- sql"
    assert seen["command"].startswith(f"{manager.base_command} bench_db -e 'source /workspace/frappe-bench/logs/")
    assert seen["command"].endswith("dump.sql'")
    assert not seen["host_path"].exists()  # cleaned up after a successful import


def test_a_failed_import_is_reported_as_an_import_failure_and_still_cleans_up(tmp_path):
    bench_path = tmp_path / "bench"
    manager = make_manager(running=True, bench_path=bench_path)
    manager.docker_client.compose.exec.side_effect = docker_error(stderr=["nope"])
    dump = tmp_path / "dump.sql"
    dump.write_text("-- sql")
    with (
        mock.patch.object(MariaDBManager, "check_db_exists", return_value=True),
        pytest.raises(DatabaseServiceDBImportFailed),
    ):
        manager.db_import("bench_db", dump)

    logs_dir = bench_path / "workspace" / "frappe-bench" / "logs"
    assert list(logs_dir.iterdir()) == []  # staged dump removed despite the failed import


# --- retry_on_connection_refused: readiness means the next query gets through (gap b) ---


def test_a_refused_connection_is_retried_until_the_query_gets_through():
    """The exact race wait_till_db_start's own ping cannot see: a ping run INSIDE the server's
    own container can go green before a SIBLING container's connection to it succeeds, so the
    real query that follows still has to survive that window on its own."""
    manager = make_manager(running=True)
    refused = docker_error(stderr=["ERROR 2003 (HY000): Can't connect to MySQL server on 'global-db' (115)"])
    manager.docker_client.compose.exec.side_effect = [refused, refused, make_output(["row1"])]

    with mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep") as sleep:
        result = manager.db_run_query("'SELECT 1;'", capture_output=True)

    assert result.stdout == ["row1"]
    assert manager.docker_client.compose.exec.call_count == 3
    assert sleep.call_count == 2


def test_a_refused_db_export_all_is_retried_until_it_gets_through(tmp_path):
    """Pins the exact failure measured in a real upgrade: `mariadb-dump --all-databases` hit
    "Can't connect ... (115)" ~0.3s after the server started, because the wait that preceded it
    had no-op'd (gap a) -- this is the second, independent guard.

    The DDL-counter queries bracketing the dump (see `DDL_STATEMENT_COUNTERS`) do not retry on
    their own -- only the dump's own connection-refused retry sleeps -- so they get their own
    successful responses either side of the refused/retried pair.
    """
    manager = make_manager(running=True)
    refused = docker_error(stderr=["Can't connect to server on 'global-db' (115)"])
    manager.docker_client.compose.exec.side_effect = [make_output(), refused, make_output(), make_output()]

    with mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep") as sleep:
        manager.db_export_all(tmp_path / "all.sql")

    assert manager.docker_client.compose.exec.call_count == 4
    sleep.assert_called_once()


def test_a_non_connection_failure_is_never_retried():
    """Bad SQL, access denied, disk full: none of these are the server still starting up, and
    retrying them would just delay a failure that was never going to resolve itself."""
    manager = make_manager(running=True)
    manager.docker_client.compose.exec.side_effect = docker_error(stderr=["boom"])

    with (
        mock.patch("frappe_manager.services_manager.database_service_manager.time.sleep") as sleep,
        pytest.raises(DockerException),
    ):
        manager.db_run_query("'SELECT 1;'")

    assert manager.docker_client.compose.exec.call_count == 1
    sleep.assert_not_called()


def test_exhausting_the_retry_window_raises_the_same_timeout_wait_till_db_start_does():
    """Not the raw docker error: the caller already knows "connection refused" from the error
    text, what it does not know is whether that was a transient startup race or a server that is
    genuinely never coming up -- and bounding it the same way wait_till_db_start does answers
    with the same, familiar exception either way."""
    from frappe_manager.services_manager.database_service_manager import (
        MARIADB_CONNECTION_REFUSED_MARKERS,
        retry_on_connection_refused,
    )

    refused = docker_error(stderr=["Can't connect to server on 'global-db' (115)"])

    def always_refuses():
        raise refused

    with pytest.raises(DatabaseServiceStartTimeout, match="mariadb"):
        retry_on_connection_refused(
            always_refuses,
            markers=MARIADB_CONNECTION_REFUSED_MARKERS,
            service_name="mariadb",
            total_timeout=0,
            interval=0,
        )



def test_a_failed_dump_names_the_tool_s_own_error_not_just_that_it_failed(tmp_path):
    """"DB export failed for db name --all-databases" names nothing an operator can act on.

    Measured live during a migration: the real cause sat in the debug log while the console
    showed only the summary, so the run looked like a mystery instead of a version refusal.
    """
    from frappe_manager.docker.docker_exceptions import DockerException
    from frappe_manager.docker.subprocess_output import SubprocessOutput
    from frappe_manager.services_manager.services_exceptions import DatabaseServiceDBExportFailed, dump_tool_reason

    refusal = "mariadb-dump: Got error: 1045: Access denied for user 'root'@'localhost'"
    error = DockerException(
        ["docker", "compose", "run", "global-db"],
        SubprocessOutput(stdout=[], stderr=["connecting", refusal], combined=[], exit_code=2),
    )

    assert dump_tool_reason(error) == f"connecting\n{refusal}"
    assert refusal in str(DatabaseServiceDBExportFailed("global-db", "--all-databases", dump_tool_reason(error)))


def test_a_dump_failure_with_nothing_on_stderr_still_reads_as_a_sentence():
    """No stderr must not produce a dangling colon."""
    from frappe_manager.services_manager.services_exceptions import DatabaseServiceDBExportFailed

    assert str(DatabaseServiceDBExportFailed("global-db", "bench_db")).endswith("bench_db.")
