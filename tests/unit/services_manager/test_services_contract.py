"""Characterization of `ServicesManager`: the lifecycle of the shared global services stack.

`services.py` manages the one mariadb + nginx-proxy stack that every bench on the machine
depends on. It is the only place that decides:

* whether the stack must be **created** at all (`self.path.exists()`), and what happens when that
  creation fails (`ServicesNotCreated`, chained from the original error);
* whether a compose file that should exist has vanished (`ServicesComposeNotExist`);
* whether the stack must be **started** before a command can run, and the deliberate exemption for
  `fm service ...` subcommands which must be able to act on a stopped stack;
* the difference between a service being **absent**, **stopped** and **running** -- three states
  that `is_service_running` collapses into one boolean, and which drive whether `compose up` is
  issued at all;
* the platform split (Darwin gets a different template and no explicit container user).

None of that is covered elsewhere, and a refactor here breaks every bench at once. These tests pin
current behaviour, mocking docker at the `DockerClient`/`ComposeFile` seam and using `tmp_path` for
the filesystem. No test reaches a docker daemon, a network, or a real ~/frappe.
"""

import contextlib
import os
import re
from pathlib import Path
from unittest import mock

import pytest
import typer

from frappe_manager import MARIADB_IMAGE
from frappe_manager.docker import ComposeServiceNotFound
from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.output_manager.rich_output import RichOutputHandler
from frappe_manager.services_manager.services import ServicesManager
from frappe_manager.services_manager.services_exceptions import (
    DatabaseServiceStartTimeout,
    ServicesException,
    ServicesNotCreated,
)
from frappe_manager.site_manager.bench_config import DatabaseEngine
from frappe_manager.utils.datadir_park import write_marker
from frappe_manager.utils.helpers import get_template_path

SERVICES_MODULE = "frappe_manager.services_manager.services"


def _on_linux():
    """The gid self-heal (`sync_proxy_gid`, `proxy_docker_gid_mismatch`) is a Darwin no-op, so
    every test exercising its Linux branch must pin the platform rather than inherit whatever
    OS actually runs the suite."""
    return mock.patch(f"{SERVICES_MODULE}.platform.system", return_value="Linux")


def make_manager(
    path: Path,
    *,
    services=("mariadb", "nginx-proxy"),
    containers=None,
    statuses=None,
    invoked_subcommand: str | None = None,
) -> ServicesManager:
    """A ServicesManager with the collaborators `init()` would have installed, all mocked."""
    manager = ServicesManager(
        path=path,
        invoked_subcommand=invoked_subcommand,
        output_handler=mock.MagicMock(),
    )
    containers = (
        containers
        if containers is not None
        else {"mariadb": "fm-mariadb", "nginx-proxy": "fm-nginx-proxy"}
    )
    # init() installs proxy_storage; start_service reconciles the standalone vhosts from it. The
    # directory is deliberately absent so that reconcile is a no-op here.
    manager.proxy_storage = mock.MagicMock()
    manager.proxy_storage.dirs.confd.host = path / "confd"
    manager.compose_file_manager = mock.MagicMock()
    manager.compose_file_manager.get_services_list.return_value = list(services)
    manager.compose_file_manager.get_container_names.return_value = containers
    # sync_proxy_gid's own tests opt in explicitly; every other test here must not have the
    # new self-heal pass fire a `compose up` or `write_to_file` nobody asked it to assert on.
    manager.compose_file_manager.get_user.return_value = None
    manager.docker_client = mock.MagicMock()
    manager.docker_client.compose.get_all_services_status.return_value = (
        statuses
        if statuses is not None
        else [{"Name": container, "Service": service, "State": "running"} for service, container in containers.items()]
    )
    # entrypoint_checks calls this unconditionally (even when start=False) once the database
    # manager is wired. It scans the REAL ~/frappe/sites for which engines are in use, which is
    # both undesired here (this file pins the stack's create/start/stop lifecycle, not engine
    # reconciliation -- see test_database_service_suppression.py) and host-dependent: on a
    # machine with a real mariadb bench it fired an extra unasserted `compose up`.
    manager.reconcile_database_services = mock.MagicMock()
    return manager


def running_statuses(containers: dict, states: dict) -> list[dict]:
    return [
        {"Name": container, "Service": service, "State": states[service]}
        for service, container in containers.items()
        if service in states
    ]


def write_compose(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    compose = path / "docker-compose.yml"
    compose.write_text("services: {}\n")
    return compose


def test_the_compose_path_is_always_derived_from_the_services_directory(tmp_path):
    manager = ServicesManager(path=tmp_path / "services", output_handler=mock.MagicMock())

    assert manager.compose_path == tmp_path / "services" / "docker-compose.yml"


def test_the_invoked_subcommand_is_remembered_because_it_gates_auto_start(tmp_path):
    assert ServicesManager(path=tmp_path, output_handler=mock.MagicMock()).invoked_subcommand is None
    assert (
        ServicesManager(
            path=tmp_path, invoked_subcommand="services", output_handler=mock.MagicMock()
        ).invoked_subcommand
        == "services"
    )


def test_a_manager_without_an_output_handler_gets_its_own_rich_handler(tmp_path):
    assert isinstance(ServicesManager(path=tmp_path).output, RichOutputHandler)


# --- init(): wiring and the platform split ---


class InitHarness:
    """The collaborators `init()` constructs, mocked at the services module seam."""

    def __init__(self, stack: contextlib.ExitStack):
        enter = stack.enter_context
        self.compose_file = enter(mock.patch(f"{SERVICES_MODULE}.ComposeFile"))
        self.docker_client = enter(mock.patch(f"{SERVICES_MODULE}.DockerClient"))
        self.proxy_storage = enter(mock.patch(f"{SERVICES_MODULE}.ProxyStoragePaths"))
        self.nginx_controller = enter(mock.patch(f"{SERVICES_MODULE}.NginxController"))
        self.write_headers = enter(mock.patch.object(ServicesManager, "set_frappe_headers_conf"))


@contextlib.contextmanager
def init_harness(system: str = "Linux"):
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch(f"{SERVICES_MODULE}.platform.system", return_value=system))
        yield InitHarness(stack)


@pytest.mark.parametrize(
    ("system", "expected_template"),
    [("Darwin", "docker-compose.services.osx.tmpl"), ("Linux", "docker-compose.services.tmpl")],
)
def test_init_picks_the_compose_template_that_matches_the_host_platform(tmp_path, system, expected_template):
    with init_harness(system) as harness:
        ServicesManager(path=tmp_path, output_handler=mock.MagicMock()).init()

    assert harness.compose_file.call_args.args[0] == tmp_path / "docker-compose.yml"
    assert harness.compose_file.call_args.kwargs["template_name"] == expected_template


def test_init_points_the_docker_client_at_the_services_compose_file(tmp_path):
    output = mock.MagicMock()
    with init_harness() as harness:
        ServicesManager(path=tmp_path, output_handler=output).init()

    harness.docker_client.assert_called_once_with(
        compose_file_path=tmp_path / "docker-compose.yml",
        output=output,
    )


def test_init_wires_the_proxy_against_the_nginx_proxy_service(tmp_path):
    with init_harness() as harness:
        ServicesManager(path=tmp_path, output_handler=mock.MagicMock()).init()

    compose_file = harness.compose_file.return_value
    harness.proxy_storage.assert_called_once_with("nginx-proxy", compose_file)
    harness.nginx_controller.assert_called_once_with(
        "nginx-proxy",
        compose_file,
        harness.docker_client.return_value,
    )


def test_init_keeps_the_legacy_proxy_manager_facade_pointing_at_the_new_collaborators(tmp_path):
    """Older call sites still say `services.proxy_manager.restart()`; that must stay wired."""
    with init_harness() as harness:
        manager = ServicesManager(path=tmp_path, output_handler=mock.MagicMock())
        manager.init()

    assert manager.proxy_manager.dirs is harness.proxy_storage.return_value.dirs
    assert manager.proxy_manager.restart is harness.nginx_controller.return_value.restart
    assert manager.proxy_manager.reload is harness.nginx_controller.return_value.reload


def test_init_writes_the_fm_headers_conf_into_the_proxy_confd_mount(tmp_path):
    with init_harness() as harness:
        harness.proxy_storage.return_value.dirs.confd.host = tmp_path / "confd"
        manager = ServicesManager(path=tmp_path, output_handler=mock.MagicMock())
        manager.init()

    assert manager.fm_headers_path == tmp_path / "confd" / "fm_headers.conf"
    harness.write_headers.assert_called_once_with()


def test_the_headers_conf_is_written_from_the_shipped_template(tmp_path):
    template = tmp_path / "fm_headers.conf.tmpl"
    template.write_text("add_header X-Fm test;")
    confd = tmp_path / "confd"
    confd.mkdir()

    manager = ServicesManager(path=tmp_path, output_handler=mock.MagicMock())
    manager.fm_headers_path = confd / "fm_headers.conf"
    with mock.patch(f"{SERVICES_MODULE}.get_template_path", return_value=template):
        manager.set_frappe_headers_conf()

    assert manager.fm_headers_path.read_text() == "add_header X-Fm test;"


def test_the_shipped_headers_conf_hides_the_version_and_the_server_banner():
    """This file is served to the public internet on every request of every bench. It used to carry
    `X-Powered-By: Frappe-Manager v<exact version>`, which hands a scanner the release to look up
    known issues for, and nginx-proxy sets server_tokens only inside its own default server, so
    every bench answered with `Server: nginx/<version>` too."""
    shipped = get_template_path("fm_headers.conf.tmpl").read_text()

    assert "server_tokens off;" in shipped
    assert "X-Powered-By" in shipped
    assert "current_version" not in shipped
    assert not re.search(r"\d+\.\d+\.\d+", shipped)


def test_no_headers_conf_is_written_when_the_proxy_confd_mount_does_not_exist_yet(tmp_path):
    manager = ServicesManager(path=tmp_path, output_handler=mock.MagicMock())
    manager.fm_headers_path = tmp_path / "absent" / "fm_headers.conf"

    with mock.patch(f"{SERVICES_MODULE}.get_template_path") as template_path:
        manager.set_frappe_headers_conf()

    template_path.assert_not_called()
    assert not manager.fm_headers_path.exists()


# --- exists() ---


def test_the_stack_exists_only_when_its_compose_file_is_on_disk(tmp_path):
    manager = ServicesManager(path=tmp_path, output_handler=mock.MagicMock())
    assert manager.exists() is False

    write_compose(tmp_path)
    assert manager.exists() is True


# --- entrypoint_checks: creation branch ---


def _patch_database_manager():
    return (
        mock.patch(f"{SERVICES_MODULE}.MariaDBManager"),
        mock.patch(f"{SERVICES_MODULE}.DatabaseServerServiceInfo"),
    )


def test_a_missing_services_directory_triggers_a_clean_creation_and_an_image_pull(tmp_path):
    services_path = tmp_path / "services"
    manager = make_manager(services_path)
    manager.compose_file_manager.get_all_images.return_value = {
        "mariadb": {"name": "mariadb", "tag": "11.8", "digest": None, "image": "mariadb:11.8"},
    }
    manager.docker_client.image_exists.return_value = False
    maria, info = _patch_database_manager()
    with maria, info, mock.patch.object(ServicesManager, "create") as create:
        create.side_effect = lambda **_: write_compose(services_path)
        manager.entrypoint_checks()

    create.assert_called_once_with(clean_install=True)
    manager.docker_client.compose.pull.assert_called_once_with(services=["mariadb"], stream=False)


def test_a_host_preloaded_with_every_image_pulls_nothing_on_first_create(tmp_path):
    """An air-gapped or preloaded host has every stock image already on disk; a blind pull would
    fail outright with no registry to reach even though nothing is actually missing."""
    services_path = tmp_path / "services"
    manager = make_manager(services_path)
    manager.compose_file_manager.get_all_images.return_value = {
        "mariadb": {"name": "mariadb", "tag": "11.8", "digest": None, "image": "mariadb:11.8"},
    }
    manager.docker_client.image_exists.return_value = True
    maria, info = _patch_database_manager()
    with maria, info, mock.patch.object(ServicesManager, "create") as create:
        create.side_effect = lambda **_: write_compose(services_path)
        manager.entrypoint_checks()

    manager.docker_client.compose.pull.assert_not_called()


def test_only_the_genuinely_missing_image_is_pulled_on_first_create(tmp_path):
    services_path = tmp_path / "services"
    manager = make_manager(services_path)
    manager.compose_file_manager.get_all_images.return_value = {
        "mariadb": {"name": "mariadb", "tag": "11.8", "digest": None, "image": "mariadb:11.8"},
        "nginx-proxy": {
            "name": "nginxproxy/nginx-proxy",
            "tag": "1.6",
            "digest": None,
            "image": "nginxproxy/nginx-proxy:1.6",
        },
    }
    manager.docker_client.image_exists.side_effect = lambda ref: ref == "nginxproxy/nginx-proxy:1.6"
    maria, info = _patch_database_manager()
    with maria, info, mock.patch.object(ServicesManager, "create") as create:
        create.side_effect = lambda **_: write_compose(services_path)
        manager.entrypoint_checks()

    manager.docker_client.compose.pull.assert_called_once_with(services=["mariadb"], stream=False)


def test_a_services_directory_with_no_compose_file_is_provisioned_rather_than_refused(tmp_path):
    """What `fm self uninstall` leaves when root-owned bind mounts defeat the removal: the next
    command must build the stack, not refuse with 'global services has taken a down'."""
    services_path = tmp_path / "services"
    (services_path / "nginx-proxy" / "cache").mkdir(parents=True)
    manager = make_manager(services_path)
    maria, info = _patch_database_manager()
    with maria, info, mock.patch.object(ServicesManager, "create") as create:
        create.side_effect = lambda **_: write_compose(services_path)
        manager.entrypoint_checks()

    create.assert_called_once_with(clean_install=True)


def test_creation_without_start_never_brings_the_stack_up(tmp_path):
    services_path = tmp_path / "services"
    manager = make_manager(services_path)
    maria, info = _patch_database_manager()
    with maria, info, mock.patch.object(ServicesManager, "create") as create:
        create.side_effect = lambda **_: write_compose(services_path)
        manager.entrypoint_checks(start=False)

    manager.docker_client.compose.up.assert_not_called()


def test_creation_with_start_brings_the_stack_up_without_pulling_again(tmp_path):
    """`pull="never"` -- the explicit pull above already fetched the images."""
    services_path = tmp_path / "services"
    manager = make_manager(services_path)
    maria, info = _patch_database_manager()
    with maria, info, mock.patch.object(ServicesManager, "create") as create:
        create.side_effect = lambda **_: write_compose(services_path)
        manager.entrypoint_checks(start=True)

    assert manager.docker_client.compose.up.call_args_list == [
        mock.call(services=[], detach=True, pull="never"),
    ]


def test_a_failed_creation_is_reported_as_services_not_created_and_keeps_the_original_cause(tmp_path):
    manager = make_manager(tmp_path / "services")
    cause = RuntimeError("disk full")
    maria, info = _patch_database_manager()
    with (
        maria,
        info,
        mock.patch.object(ServicesManager, "create", side_effect=cause),
        pytest.raises(ServicesNotCreated) as excinfo,
    ):
        manager.entrypoint_checks()

    assert excinfo.value.__cause__ is cause
    # `output.error()` ALWAYS raises, so it used to propagate the raw cause and the
    # ServicesNotCreated wrapper below it was dead code, along with the caller's
    # `except ServicesNotCreated: remove_itself()` cleanup of the half-built directory.
    manager.output.display_error.assert_called_once()
    manager.output.error.assert_not_called()
    manager.docker_client.compose.pull.assert_not_called()


def test_a_failed_creation_still_wraps_the_cause_with_the_real_output_handler(tmp_path):
    """The teeth for the above: with a MagicMock handler `output.error()` returns, so the wrapper
    below it appeared to work. Against the REAL handler, `error()` raises and the raw cause
    escaped instead, taking the caller's `except ServicesNotCreated: remove_itself()` with it and
    leaving a half-built ~/frappe/services no fm command recovers.
    """
    services_path = tmp_path / "services"
    manager = make_manager(services_path)
    manager.output = RichOutputHandler()
    cause = RuntimeError("disk full")
    maria, info = _patch_database_manager()
    with (
        maria,
        info,
        mock.patch.object(ServicesManager, "create", side_effect=cause),
        pytest.raises(ServicesNotCreated) as excinfo,
    ):
        manager.entrypoint_checks()

    assert excinfo.value.__cause__ is cause


def test_an_existing_services_directory_is_never_recreated(tmp_path):
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    maria, info = _patch_database_manager()
    with maria, info, mock.patch.object(ServicesManager, "create") as create:
        manager.entrypoint_checks()

    create.assert_not_called()
    manager.docker_client.compose.pull.assert_not_called()



# --- entrypoint_checks: start branch ---


def test_a_fully_running_stack_is_left_alone(tmp_path):
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    maria, info = _patch_database_manager()
    with maria, info:
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.up.assert_not_called()
    manager.compose_file_manager.get_services_list.assert_any_call(exclude_disabled=True)


def test_a_partly_stopped_stack_is_brought_up_pulling_only_what_is_missing(tmp_path):
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb", "nginx-proxy": "fm-nginx-proxy"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "running", "nginx-proxy": "exited"}),
    )
    maria, info = _patch_database_manager()
    with maria, info:
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.up.assert_called_once_with(services=[], pull="never", detach=True)


def test_a_service_with_no_container_row_at_all_counts_as_not_running(tmp_path):
    """Absent is not the same as stopped, but both must lead to a start."""
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb", "nginx-proxy": "fm-nginx-proxy"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "running"}),
    )
    maria, info = _patch_database_manager()
    with maria, info:
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.up.assert_called_once_with(services=[], pull="never", detach=True)


def test_a_stopped_stack_restarts_without_pulling_an_image_present_via_its_paired_tag(tmp_path):
    """mariadb is digest-pinned (templates/compose.images.yml); a preloaded air-gapped host
    carries it, after a `docker load`, under the paired tag only -- the same gap
    `test_restart_recreate_skips_the_pull_when_present_via_its_paired_tag` covers for a targeted
    recreate, here for the whole-stack restart this branch runs on a reboot."""
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb", "nginx-proxy": "fm-nginx-proxy"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "exited", "nginx-proxy": "running"}),
    )
    manager.compose_file_manager.get_all_images.return_value = {
        "mariadb": {"name": "mariadb", "tag": "11.8", "digest": "sha256:aaa", "image": "mariadb:11.8@sha256:aaa"},
    }
    manager.compose_file_manager.is_service_profile_disabled.return_value = False
    manager.docker_client.image_exists.side_effect = lambda ref: ref == "mariadb:11.8"
    manager.docker_client.image_repo_digests.return_value = []
    maria, info = _patch_database_manager()
    with maria, info:
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.pull.assert_not_called()
    manager.docker_client.compose.up.assert_called_once_with(services=[], pull="never", detach=True)


def test_a_stopped_stack_restart_pulls_a_genuinely_missing_image(tmp_path):
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb", "nginx-proxy": "fm-nginx-proxy"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "exited", "nginx-proxy": "running"}),
    )
    manager.compose_file_manager.get_all_images.return_value = {
        "mariadb": {"name": "mariadb", "tag": "11.8", "digest": "sha256:aaa", "image": "mariadb:11.8@sha256:aaa"},
    }
    manager.compose_file_manager.is_service_profile_disabled.return_value = False
    manager.docker_client.image_exists.return_value = False
    maria, info = _patch_database_manager()
    with maria, info:
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.pull.assert_called_once_with(services=["mariadb"], stream=False)
    manager.docker_client.compose.up.assert_called_once_with(services=[], pull="never", detach=True)


def test_a_stopped_stack_restart_missing_and_offline_fails_with_the_clear_pull_cause(tmp_path):
    """Docker's own raw pull refusal must not reach the operator here -- the same remedy the
    first-install prefetch and the recreate-restart path already show is reused, not reinvented."""
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb", "nginx-proxy": "fm-nginx-proxy"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "exited", "nginx-proxy": "running"}),
    )
    manager.compose_file_manager.get_all_images.return_value = {
        "mariadb": {"name": "mariadb", "tag": "11.8", "digest": "sha256:aaa", "image": "mariadb:11.8@sha256:aaa"},
    }
    manager.compose_file_manager.is_service_profile_disabled.return_value = False
    manager.docker_client.image_exists.return_value = False
    line = "dial tcp: lookup registry-1.docker.io: no such host"
    manager.docker_client.compose.pull.side_effect = DockerException(
        ["docker", "compose", "pull"],
        SubprocessOutput(stdout=[], stderr=[line], combined=[line], exit_code=1),
    )
    maria, info = _patch_database_manager()

    with maria, info, pytest.raises(typer.Exit):
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.up.assert_not_called()
    assert "could not reach" in manager.output.display_error.call_args.args[0]


def test_status_rows_for_foreign_containers_are_ignored(tmp_path):
    """`get_all_services_status` can report containers that are not part of this stack."""
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb", "nginx-proxy": "fm-nginx-proxy"}
    statuses = running_statuses(containers, {"mariadb": "running", "nginx-proxy": "running"})
    statuses.append({"Name": "some-other-bench", "Service": "mariadb", "State": "exited"})
    manager = make_manager(tmp_path, containers=containers, statuses=statuses)
    maria, info = _patch_database_manager()
    with maria, info:
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.up.assert_not_called()


# --- entrypoint_checks: proxy gid self-heal ---


def test_a_running_proxys_stale_gid_is_corrected_and_recreated(tmp_path):
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_user.return_value = "1001:111"
    maria, info = _patch_database_manager()

    with maria, info, _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        manager.entrypoint_checks(start=True)

    manager.compose_file_manager.set_user.assert_called_once_with("nginx-proxy", "1001", 112)
    manager.compose_file_manager.write_to_file.assert_called_once_with()
    assert manager.docker_client.compose.up.call_args_list == [
        mock.call(services=["nginx-proxy"], detach=True, force_recreate=True, pull="never"),
    ]
    # The wording is the operator's to change; what must survive a rewrite is that the message
    # names BOTH gids, so the reader can tell which way it moved.
    (said,) = manager.output.effect.call_args.args
    assert "111" in said and "112" in said


def test_a_stopped_proxys_stale_gid_needs_no_separate_recreate(tmp_path):
    """The general `compose up` a few lines down already creates it fresh off the corrected
    file -- a second, targeted recreate would be redundant."""
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb", "nginx-proxy": "fm-nginx-proxy"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "running", "nginx-proxy": "exited"}),
    )
    manager.compose_file_manager.get_user.return_value = "1001:111"
    maria, info = _patch_database_manager()

    with maria, info, _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        manager.entrypoint_checks(start=True)

    manager.compose_file_manager.set_user.assert_called_once_with("nginx-proxy", "1001", 112)
    assert manager.docker_client.compose.up.call_args_list == [
        mock.call(services=[], pull="never", detach=True),
    ]


def test_a_correct_gid_triggers_no_write_and_no_extra_recreate(tmp_path):
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_user.return_value = "1001:112"
    maria, info = _patch_database_manager()

    with maria, info, _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        manager.entrypoint_checks(start=True)

    manager.compose_file_manager.set_user.assert_not_called()
    manager.compose_file_manager.write_to_file.assert_not_called()
    manager.docker_client.compose.up.assert_not_called()


def test_a_failed_recreate_after_a_gid_fix_warns_instead_of_failing_the_command(tmp_path):
    """The corrected gid stays on disk either way -- the next start retries the same recreate,
    and `proxy_docker_gid_mismatch` (`fmx services info`) is the backstop while it keeps failing."""
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_user.return_value = "1001:111"
    manager.docker_client.compose.up.side_effect = DockerException(
        ["docker", "compose", "up"], SubprocessOutput(stdout=[], stderr=[], combined=[], exit_code=1)
    )
    maria, info = _patch_database_manager()

    with maria, info, _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        manager.entrypoint_checks(start=True)  # must not raise

    # Wording is the operator's; the load-bearing part is that a failed recreate still names the
    # command that finishes the job, since the corrected gid alone changes nothing until then.
    (warned,) = manager.output.warning.call_args.args
    assert "fmx services restart nginx-proxy --recreate" in warned


def test_darwin_never_runs_the_gid_self_heal(tmp_path):
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_user.return_value = "1001:111"
    maria, info = _patch_database_manager()

    with maria, info, mock.patch(f"{SERVICES_MODULE}.platform.system", return_value="Darwin"):
        manager.entrypoint_checks(start=True)

    manager.compose_file_manager.set_user.assert_not_called()
    manager.docker_client.compose.up.assert_not_called()


# --- entrypoint_checks: parked datadir marker ---


def test_entrypoint_checks_refuses_to_start_while_the_datadir_is_parked(tmp_path):
    """A migration rollback moved the datadir aside and left this marker; starting the engine
    now is exactly how an empty bind-mount path gets a fresh database created over the gap."""
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    write_marker(tmp_path, engine="mariadb", parked_to=tmp_path / "backups" / "mariadb-datadir-upgraded")
    maria, info = _patch_database_manager()

    with maria, info, pytest.raises(typer.Exit):
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.up.assert_not_called()


@pytest.mark.parametrize("family", ["services", "self", "compose", "list", "info", "logs", "ssl list", "tools status"])
def test_the_exempt_command_families_do_not_auto_start_the_stack(tmp_path, family):
    """`fm services stop mariadb`, `fm self stop` and `fm compose BENCH ps` must act on a
    stopped stack, not start it: the first two act ON the stack, and `compose` is a diagnostic
    passthrough that must report a stopped stack as stopped. The OBSERVERS (`fm list`,
    `fm info`, ...) hold no host lock so they can run DURING a migration; an auto-start here
    would boot the half-migrated stack, so they report the stack as they find it instead.

    This used to be pinned as `invoked_subcommand="service"`, which no command ever produces: the
    root callback passes `ctx.invoked_subcommand`, and for a sub-Typer registered as
    `add_typer(services_app, name="services")` that value is the GROUP name. The guard was
    therefore dead, and `fm services stop mariadb` first ran `compose up` for both globals --
    restarting a `nginx-proxy` the operator had deliberately stopped.

    `compose` is top-level, so for it the value is the command name itself.
    """
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "exited"}),
        invoked_subcommand=family,
    )
    maria, info = _patch_database_manager()
    with maria, info:
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.up.assert_not_called()
    manager.docker_client.compose.get_all_services_status.assert_not_called()


def test_services_family_entrypoint_checks_never_writes_a_real_fm_config_toml(tmp_path):
    """V9 (`fmx services migrate --dry-run` on an up-to-date host): `app_callback` calls
    `entrypoint_checks(start=True)` for EVERY command before the command body ever sees
    `--dry-run` -- the flag lives on the command, not the callback, so a self-heal or network
    seed wired outside the family exemption above would fire on a dry run too. Every other test
    in this file proves the exemption by asserting a MOCKED collaborator was not called; a mock
    standing in for `FMConfigManager` would keep passing even if a write slipped through some
    other caller of the real class. This drives the real `FMConfigManager` against a real file
    on disk and checks its bytes, catching that regardless of which call would have done it.
    """
    fm_config_path = tmp_path / "fm_config.toml"
    fm_config_path.write_text('[schema]\nversion = "1.0.0"\n[network]\nsubnet_cidr = "10.5.0.0/24"\n')
    before = fm_config_path.read_bytes()

    real_import_from_toml = FMConfigManager.import_from_toml.__func__

    def _import_from_the_tmp_file(cls, path=fm_config_path):
        return real_import_from_toml(cls, path)

    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb", "nginx-proxy": "fm-nginx-proxy"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "exited", "nginx-proxy": "exited"}),
        invoked_subcommand="services migrate",
    )
    maria, info = _patch_database_manager()
    with (
        maria,
        info,
        mock.patch.object(FMConfigManager, "import_from_toml", classmethod(_import_from_the_tmp_file)),
    ):
        manager.entrypoint_checks(start=True)

    assert fm_config_path.read_bytes() == before


@pytest.mark.parametrize("family", ["start", "create", None])
def test_every_other_command_still_gets_the_stack_started(tmp_path, family):
    """The exemption is narrow: a bench command on a stopped stack must still bring it up."""
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "exited"}),
        invoked_subcommand=family,
    )
    maria, info = _patch_database_manager()
    with maria, info:
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.up.assert_called_once_with(services=[], pull="never", detach=True)


# --- entrypoint_checks: database readiness before "started" ---


def test_a_restarted_mariadb_is_waited_on_before_the_stack_is_announced_started(tmp_path):
    """Compose marks a just-restarted mariadb "running" well before it answers a client; the
    very next caller back (often a migration's db backup) must not race that window."""
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "exited"}),
    )
    maria, info = _patch_database_manager()
    with maria as maria_cls, info:
        manager.entrypoint_checks(start=True)

    maria_cls.return_value.wait_till_db_start.assert_called_once_with()


def test_mariadb_that_never_answers_fails_before_the_started_message_is_printed(tmp_path):
    """Proves the ordering, not just that the wait happens: a database that never answers
    must stop "Started global services" from printing, the same gate a real caller's first
    query (e.g. a migration's db backup) sits behind."""
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "exited"}),
    )
    maria, info = _patch_database_manager()
    with maria as maria_cls, info:
        maria_cls.return_value.wait_till_db_start.side_effect = DatabaseServiceStartTimeout(150, "mariadb")
        with pytest.raises(DatabaseServiceStartTimeout, match="DB failed to start, waited for 150s"):
            manager.entrypoint_checks(start=True)

    manager.output.effect.assert_not_called()


def test_an_already_running_mariadb_is_not_waited_on_again(tmp_path):
    """A stack that was never stopped costs nothing extra: no `compose up`, no wait."""
    write_compose(tmp_path)
    manager = make_manager(tmp_path)  # defaults to every service already "running"
    maria, info = _patch_database_manager()
    with maria as maria_cls, info:
        manager.entrypoint_checks(start=True)

    manager.docker_client.compose.up.assert_not_called()
    maria_cls.return_value.wait_till_db_start.assert_not_called()


def test_a_stopped_stack_is_not_started_when_start_was_not_requested(tmp_path):
    write_compose(tmp_path)
    containers = {"mariadb": "fm-mariadb"}
    manager = make_manager(
        tmp_path,
        containers=containers,
        statuses=running_statuses(containers, {"mariadb": "exited"}),
    )
    maria, info = _patch_database_manager()
    with maria, info:
        manager.entrypoint_checks(start=False)

    manager.docker_client.compose.up.assert_not_called()


def test_entrypoint_checks_always_installs_a_database_manager_for_the_mariadb(tmp_path):
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    maria, info = _patch_database_manager()
    with maria as maria_cls, info as info_cls:
        manager.entrypoint_checks()

    info_cls.import_from_compose_file.assert_called_once_with("mariadb", manager.compose_file_manager)
    maria_cls.assert_called_once_with(
        info_cls.import_from_compose_file.return_value,
        manager.compose_file_manager,
        manager.docker_client,
        output_handler=manager.output,
    )
    assert manager.database_manager is maria_cls.return_value


# --- wait_for_database_services(): resolved by name, not a fixed string (gap a) ---


def test_wait_for_database_services_finds_mariadb_under_its_pre_rename_global_db_name(tmp_path):
    """A still-0.19.0/0.20.0 host's compose carries `global-db`, not `mariadb`, until the rename
    step inside `fmx services migrate` reaches it -- and that same migration starts the shared
    stack and queries it (the whole-engine dump) BEFORE the rename runs. Checking only "mariadb"
    left this wait a no-op for exactly that window, so the dump raced the server's own startup
    with nobody waiting at all."""
    manager = make_manager(tmp_path, services=("global-db", "nginx-proxy"))
    maria, info = _patch_database_manager()
    with maria as maria_cls, info as info_cls:
        manager.wait_for_database_services()

    info_cls.import_from_compose_file.assert_called_once_with("global-db", manager.compose_file_manager)
    maria_cls.return_value.wait_till_db_start.assert_called_once_with()


def test_wait_for_database_services_uses_the_post_rename_name_once_it_exists(tmp_path):
    manager = make_manager(tmp_path, services=("mariadb", "nginx-proxy"))
    maria, info = _patch_database_manager()
    with maria, info as info_cls:
        manager.wait_for_database_services()

    info_cls.import_from_compose_file.assert_called_once_with("mariadb", manager.compose_file_manager)


def test_wait_for_database_services_waits_on_neither_name_when_the_engine_is_disabled(tmp_path):
    manager = make_manager(tmp_path, services=("nginx-proxy",))
    maria, info = _patch_database_manager()
    with maria as maria_cls, info:
        manager.wait_for_database_services()

    maria_cls.assert_not_called()

# --- database_manager_for(mariadb) / database_server_info_for(mariadb): resilient when
# entrypoint_checks never wired `database_manager` (gap b) ---


def test_database_manager_for_mariadb_returns_the_wired_instance_untouched(tmp_path):
    """The ordinary path: entrypoint_checks already built it, so this must not rebuild it."""
    manager = make_manager(tmp_path)
    wired = mock.MagicMock()
    manager.database_manager = wired

    assert manager.database_manager_for(DatabaseEngine.mariadb) is wired


def test_database_manager_for_mariadb_builds_one_against_mariadb_when_unwired(tmp_path):
    """`fmx delete` tolerates a broken host and skips entrypoint_checks outright, so
    `database_manager` is never set -- this is where a schema drop has to resolve it instead."""
    manager = make_manager(tmp_path, services=("mariadb", "nginx-proxy"))
    maria, info = _patch_database_manager()
    with maria as maria_cls, info as info_cls:
        result = manager.database_manager_for(DatabaseEngine.mariadb)

    info_cls.import_from_compose_file.assert_called_once_with("mariadb", manager.compose_file_manager)
    assert result is maria_cls.return_value
    assert manager.database_manager is maria_cls.return_value


def test_database_manager_for_mariadb_builds_one_against_global_db_when_unwired(tmp_path):
    """The same unwired case, on a host still on 0.19.0/0.20.0 compose or one a migration's
    rollback put back -- `global-db`, not `mariadb`."""
    manager = make_manager(tmp_path, services=("global-db", "nginx-proxy"))
    maria, info = _patch_database_manager()
    with maria, info as info_cls:
        manager.database_manager_for(DatabaseEngine.mariadb)

    info_cls.import_from_compose_file.assert_called_once_with("global-db", manager.compose_file_manager)


def test_database_manager_for_mariadb_raises_when_neither_name_is_present(tmp_path):
    """A real state on a partly created install: the services directory exists but the engine was
    never added under either name. Raising here is what lets `fmx delete` report the one site this
    could not resolve and leave its bench directory intact, instead of crashing or guessing."""
    manager = make_manager(tmp_path, services=("nginx-proxy",))

    with pytest.raises(ComposeServiceNotFound):
        manager.database_manager_for(DatabaseEngine.mariadb)


def test_database_manager_for_mariadb_only_builds_once_across_repeat_calls(tmp_path):
    """A multi-site bench drops more than one schema in the same `fmx delete` run; the second
    call must not re-read the root password file."""
    manager = make_manager(tmp_path, services=("mariadb", "nginx-proxy"))
    maria, info = _patch_database_manager()
    with maria as maria_cls, info as info_cls:
        manager.database_manager_for(DatabaseEngine.mariadb)
        manager.database_manager_for(DatabaseEngine.mariadb)

    info_cls.import_from_compose_file.assert_called_once()
    maria_cls.assert_called_once()


def test_database_server_info_for_mariadb_also_resolves_when_unwired(tmp_path):
    manager = make_manager(tmp_path, services=("global-db", "nginx-proxy"))
    maria, info = _patch_database_manager()
    with maria as maria_cls, info:
        result = manager.database_server_info_for(DatabaseEngine.mariadb)

    assert result is maria_cls.return_value.database_server_info


# --- is_service_running: absent vs stopped vs running ---


def test_a_running_service_is_reported_running(tmp_path):
    containers = {"mariadb": "fm-mariadb"}
    manager = make_manager(
        tmp_path, containers=containers, statuses=running_statuses(containers, {"mariadb": "running"})
    )

    assert manager.is_service_running("mariadb") is True


def test_a_stopped_service_is_reported_not_running(tmp_path):
    containers = {"mariadb": "fm-mariadb"}
    manager = make_manager(
        tmp_path, containers=containers, statuses=running_statuses(containers, {"mariadb": "exited"})
    )

    assert manager.is_service_running("mariadb") is False


def test_a_service_absent_from_the_compose_file_is_reported_not_running(tmp_path):
    manager = make_manager(tmp_path, containers={"mariadb": "fm-mariadb"})

    assert manager.is_service_running("nginx-proxy") is False


def test_a_declared_service_with_no_container_row_is_reported_not_running(tmp_path):
    manager = make_manager(tmp_path, containers={"mariadb": "fm-mariadb"}, statuses=[])

    assert manager.is_service_running("mariadb") is False


def _standalone_world(tmp_path, *, linked: bool):
    """A services manager whose proxy dirs are real, with one registered external domain."""
    manager = make_manager(tmp_path)
    proxy = tmp_path / "nginx-proxy"
    for name in ("confd", "certs"):
        (proxy / name).mkdir(parents=True, exist_ok=True)
    manager.proxy_storage.dirs.confd.host = proxy / "confd"
    manager.proxy_storage.dirs.certs.host = proxy / "certs"
    manager.proxy_storage.dirs.certs.container = Path("/etc/nginx/certs")
    manager.proxy_storage.dirs.html.container = Path("/usr/share/nginx/html")
    if linked:
        # Exactly how fm links a certificate: the target is the CONTAINER path, so this symlink
        # never resolves on the host.
        (proxy / "certs" / "app.example.com.crt").symlink_to("/usr/share/nginx/ssl/acmesh/app.example.com/fullchain.pem")

    (proxy / "external_domains.toml").parent.mkdir(parents=True, exist_ok=True)
    (manager.path / "nginx-proxy").mkdir(parents=True, exist_ok=True)
    (manager.path / "nginx-proxy" / "external_domains.toml").write_text(
        '[domains.app_example_com]\ndomain = "app.example.com"\nssl_type = "letsencrypt"\n'
        'added_at = "2026-01-01T00:00:00"\nchallenge_type = "http01"\nacme_client = "acme.sh"\n'
    )
    return manager, proxy


def test_reconcile_treats_a_container_path_symlink_as_a_present_certificate(tmp_path):
    """certs/<domain>.crt points into the CONTAINER filesystem, so it never resolves on the host.
    Testing it with exists() instead of lexists() answers False for every certificate fm has ever
    issued, which downgrades a working HTTPS vhost to the challenge-only block on the next start."""
    manager, proxy = _standalone_world(tmp_path, linked=True)

    assert manager.reconcile_standalone_vhosts() == ["app.example.com"]
    assert "listen 443" in (proxy / "confd" / "zz-fm-standalone-app.example.com.conf").read_text()


def test_reconcile_writes_the_challenge_only_block_when_no_certificate_is_linked(tmp_path):
    """An HTTPS block naming absent certificate files is a fatal nginx config error for the whole
    shared proxy, not just this domain."""
    manager, proxy = _standalone_world(tmp_path, linked=False)

    assert manager.reconcile_standalone_vhosts() == ["app.example.com"]
    assert "listen 443" not in (proxy / "confd" / "zz-fm-standalone-app.example.com.conf").read_text()


def test_starting_the_stack_reconciles_standalone_vhosts_first(tmp_path):
    """Written before the proxy reads conf.d; afterwards would need an extra reload and would have
    served 503 in the meantime."""
    manager, proxy = _standalone_world(tmp_path, linked=True)
    manager.wait_for_database_services = mock.MagicMock()

    manager.start_service()

    assert (proxy / "confd" / "zz-fm-standalone-app.example.com.conf").exists()
    manager.docker_client.compose.up.assert_called_once()


def test_starting_with_no_names_starts_the_whole_stack_without_pulling(tmp_path):
    manager = make_manager(tmp_path)
    manager.wait_for_database_services = mock.MagicMock()

    manager.start_service()

    manager.docker_client.compose.up.assert_called_once_with(
        services=[], detach=True, pull="never", force_recreate=False
    )


def test_starting_named_services_passes_them_through_and_can_force_a_recreate(tmp_path):
    manager = make_manager(tmp_path)
    manager.wait_for_database_services = mock.MagicMock()

    manager.start_service(["mariadb"], force_recreate=True)

    manager.docker_client.compose.up.assert_called_once_with(
        services=["mariadb"], detach=True, pull="never", force_recreate=True
    )


def test_start_service_waits_for_database_readiness_before_returning(tmp_path):
    """The dishonest version returned (and let the caller print "Started service mariadb")
    straight after a bare `compose up`, which docker marks done the moment the container is
    CREATED -- a crash-looping database passes that happily. The caller must not be able to act
    on a return here until the same readiness check the migration path already trusts
    (`wait_for_database_services`) has run."""
    manager = make_manager(tmp_path)
    manager.wait_for_database_services = mock.MagicMock()

    manager.start_service(["mariadb"])

    manager.wait_for_database_services.assert_called_once_with(services=["mariadb"])


def test_start_service_waits_on_the_whole_active_set_when_no_names_are_given(tmp_path):
    """`services=[]` means "start everything" to docker's own `up` above; the readiness wait
    must mean the same thing -- re-derive the active set the way `wait_for_database_services(None)`
    already does -- not "wait on nothing"."""
    manager = make_manager(tmp_path)
    manager.wait_for_database_services = mock.MagicMock()

    manager.start_service()

    manager.wait_for_database_services.assert_called_once_with(services=None)


def test_start_service_does_not_report_success_over_a_database_that_never_answers(tmp_path):
    """A service that never becomes ready must not be reported started: the exception from the
    readiness wait is not caught here, so a caller's own "Started" line is never reached."""
    manager = make_manager(tmp_path)
    manager.wait_for_database_services = mock.Mock(
        side_effect=DatabaseServiceStartTimeout(150, "mariadb")
    )

    with pytest.raises(DatabaseServiceStartTimeout):
        manager.start_service(["mariadb"])


def test_start_service_is_not_failed_by_a_slow_but_healthy_database(tmp_path):
    """A large database can take several retries to answer (`wait_till_db_start`'s own
    interval*timeout budget covers that); start_service imposes no bound of its own on top, so a
    wait that eventually succeeds -- however many retries it took -- must not raise here."""
    manager = make_manager(tmp_path)
    manager.wait_for_database_services = mock.Mock(return_value=None)

    manager.start_service(["mariadb"])  # must not raise

    manager.wait_for_database_services.assert_called_once_with(services=["mariadb"])


def test_start_service_waits_on_neither_name_when_only_nginx_was_touched(tmp_path):
    """nginx-proxy has no equivalent of a database answering a client; `wait_for_database_services`
    is already a no-op for it (see the gap (a) tests below), proven here through the real method
    instead of mocked away: no database manager is built, so nothing probes docker at all."""
    manager = make_manager(tmp_path)

    manager.start_service(["nginx-proxy"])

    manager.docker_client.compose.exec.assert_not_called()
    manager.docker_client.compose.run.assert_not_called()


def test_start_service_refuses_while_the_datadir_is_parked(tmp_path):
    """`_ensure_global_services_running` (migration_orchestrator.py) calls this directly,
    with no marker check of its own -- this funnel is the only thing that can refuse it."""
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    write_marker(tmp_path, engine="mariadb", parked_to=tmp_path / "backups" / "mariadb-datadir-upgraded")

    with pytest.raises(typer.Exit):
        manager.start_service()

    manager.docker_client.compose.up.assert_not_called()


def test_stopping_uses_a_bounded_default_timeout_and_honours_an_override(tmp_path):
    manager = make_manager(tmp_path)

    manager.stop_service()
    manager.stop_service(["mariadb"], timeout=1)

    assert manager.docker_client.compose.stop.call_args_list == [
        mock.call(services=[], timeout=10),
        mock.call(services=["mariadb"], timeout=1),
    ]


def test_restarting_with_no_names_restarts_the_whole_stack(tmp_path):
    manager = make_manager(tmp_path)
    manager.wait_for_database_services = mock.MagicMock()

    manager.restart_service()

    manager.docker_client.compose.restart.assert_called_once_with(services=[])


def test_restarting_with_recreate_force_recreates_instead_of_restarting_in_place(tmp_path):
    """A plain restart bounces the process inside the same container, so it never picks up a
    compose-file change (a port moved by `services ports`, a pulled image). `--recreate` on the
    CLI must reach for `compose up --force-recreate` instead."""
    manager = make_manager(tmp_path)

    manager.restart_service(["nginx-proxy"], force_recreate=True)

    manager.docker_client.compose.restart.assert_not_called()
    manager.docker_client.compose.up.assert_called_once_with(
        services=["nginx-proxy"], detach=True, force_recreate=True, pull="never", stream=False
    )


def test_restart_recreate_pulls_only_a_genuinely_missing_image(tmp_path):
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_all_images.return_value = {
        "nginx-proxy": {
            "name": "jwilder/nginx-proxy",
            "tag": "1.11",
            "digest": "sha256:bbb",
            "image": "jwilder/nginx-proxy:1.11@sha256:bbb",
        },
    }
    manager.docker_client.image_exists.return_value = False

    manager.restart_service(["nginx-proxy"], force_recreate=True)

    manager.docker_client.compose.pull.assert_called_once_with(services=["nginx-proxy"], stream=False)
    manager.docker_client.compose.up.assert_called_once_with(
        services=["nginx-proxy"], detach=True, force_recreate=True, pull="never", stream=False
    )


def test_restart_recreate_skips_the_pull_when_present_via_its_paired_tag(tmp_path):
    """`jwilder/nginx-proxy` is digest-pinned too (templates/compose.images.yml); a preloaded
    air-gapped host carries it under the paired tag only (`docker load` drops RepoDigests)."""
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_all_images.return_value = {
        "nginx-proxy": {
            "name": "jwilder/nginx-proxy",
            "tag": "1.11",
            "digest": "sha256:bbb",
            "image": "jwilder/nginx-proxy:1.11@sha256:bbb",
        },
    }
    manager.docker_client.image_exists.side_effect = lambda ref: ref == "jwilder/nginx-proxy:1.11"
    manager.docker_client.image_repo_digests.return_value = []

    manager.restart_service(["nginx-proxy"], force_recreate=True)

    manager.docker_client.compose.pull.assert_not_called()


def test_restart_recreate_missing_and_offline_fails_with_the_clear_pull_cause(tmp_path):
    """Docker's own raw pull refusal must not reach the operator here: the same remedy the
    first-install prefetch already shows (`pull_failure_cause`) is reused, not reinvented."""
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_all_images.return_value = {
        "nginx-proxy": {
            "name": "jwilder/nginx-proxy",
            "tag": "1.11",
            "digest": "sha256:bbb",
            "image": "jwilder/nginx-proxy:1.11@sha256:bbb",
        },
    }
    manager.docker_client.image_exists.return_value = False
    line = "dial tcp: lookup registry-1.docker.io: no such host"
    manager.docker_client.compose.pull.side_effect = DockerException(
        ["docker", "compose", "pull"],
        SubprocessOutput(stdout=[], stderr=[line], combined=[line], exit_code=1),
    )

    with pytest.raises(typer.Exit):
        manager.restart_service(["nginx-proxy"], force_recreate=True)

    manager.docker_client.compose.up.assert_not_called()
    assert "could not reach" in manager.output.display_error.call_args.args[0]

def test_restart_service_waits_for_database_readiness_before_returning(tmp_path):
    manager = make_manager(tmp_path)
    manager.wait_for_database_services = mock.MagicMock()

    manager.restart_service(["mariadb"])

    manager.wait_for_database_services.assert_called_once_with(services=["mariadb"])


def test_restart_service_does_not_report_success_over_a_database_that_never_answers(tmp_path):
    manager = make_manager(tmp_path)
    manager.wait_for_database_services = mock.Mock(
        side_effect=DatabaseServiceStartTimeout(150, "mariadb")
    )

    with pytest.raises(DatabaseServiceStartTimeout):
        manager.restart_service(["mariadb"])


def test_restart_service_refuses_while_the_datadir_is_parked(tmp_path):
    """Covers both branches below it (plain restart and --recreate): either one would
    restart/recreate a container over a datadir a migration rollback has moved aside."""
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    write_marker(tmp_path, engine="mariadb", parked_to=tmp_path / "backups" / "mariadb-datadir-upgraded")

    with pytest.raises(typer.Exit):
        manager.restart_service(["mariadb"], force_recreate=True)

    manager.docker_client.compose.up.assert_not_called()
    manager.docker_client.compose.restart.assert_not_called()


def test_a_parked_datadir_does_not_block_starting_a_sibling_service(tmp_path):
    """The refusal is scoped to the engine whose datadir is parked. A host mid-rollback is
    exactly where an operator needs the rest of the stack back, so refusing to start the proxy
    would turn one stopped database into a whole dark host."""
    write_compose(tmp_path)
    manager = make_manager(tmp_path)
    write_marker(tmp_path, engine="mariadb", parked_to=tmp_path / "backups" / "mariadb-datadir-upgraded")

    manager.start_service(["nginx-proxy"])

    manager.docker_client.compose.up.assert_called()


def test_generate_compose_converts_user_dicts_into_uid_gid_pairs_and_commits_once(tmp_path):
    manager = make_manager(tmp_path)
    cf = manager.compose_file_manager

    manager.generate_compose(
        {
            "environment": {"mariadb": {"A": "1"}},
            "labels": {"mariadb": {"L": "1"}},
            "user": {"mariadb": {"uid": 501, "gid": 20}},
        }
    )

    cf.with_envs.assert_called_once_with({"mariadb": {"A": "1"}})
    cf.with_labels.assert_called_once_with({"mariadb": {"L": "1"}})
    cf.with_users.assert_called_once_with({"mariadb": (501, 20)})
    cf.commit.assert_called_once_with()


def test_generate_compose_with_nothing_to_apply_never_commits(tmp_path):
    manager = make_manager(tmp_path)

    manager.generate_compose({})

    manager.compose_file_manager.commit.assert_not_called()
    manager.compose_file_manager.with_envs.assert_not_called()


def test_any_failure_while_building_the_compose_file_becomes_services_not_created(tmp_path):
    manager = make_manager(tmp_path)
    manager.compose_file_manager.with_envs.side_effect = KeyError("services")

    with pytest.raises(ServicesNotCreated):
        manager.generate_compose({"environment": {"mariadb": {"A": "1"}}})


def test_a_shell_without_a_user_does_not_pass_one_to_compose_exec(tmp_path):
    manager = make_manager(tmp_path)

    manager.shell("mariadb")

    manager.output.stop.assert_called_once_with()
    manager.docker_client.compose.exec.assert_called_once_with("mariadb", command="/bin/bash", capture_output=False)


def test_a_shell_with_a_user_execs_as_that_user(tmp_path):
    manager = make_manager(tmp_path)

    manager.shell("mariadb", user="frappe")

    manager.docker_client.compose.exec.assert_called_once_with(
        "mariadb", user="frappe", command="/bin/bash", capture_output=False
    )


def test_a_nonzero_shell_exit_is_propagated_as_the_commands_exit_code(tmp_path):
    """`fm shell` for a bench execs into the container and propagates its status; the global
    services shell used to print the code and then exit 0, so no script could tell the two apart."""
    manager = make_manager(tmp_path)
    manager.docker_client.compose.exec.side_effect = DockerException(
        ["docker", "compose", "exec"],
        SubprocessOutput(stdout=[], stderr=[], combined=[], exit_code=130),
    )

    with pytest.raises(typer.Exit) as excinfo:
        manager.shell("mariadb")

    assert excinfo.value.exit_code == 130
    assert "130" in manager.output.info.call_args.args[0]


def test_removing_the_stack_deletes_the_whole_services_directory(tmp_path):
    services_path = tmp_path / "services"
    (services_path / "mariadb").mkdir(parents=True)
    (services_path / "mariadb" / "x").write_text("data")
    manager = ServicesManager(path=services_path, output_handler=mock.MagicMock())
    manager.docker_client = mock.MagicMock()
    manager.docker_client.network_ls.return_value = []

    manager.remove_itself()

    assert not services_path.exists()


# --- create(): the parts that decide what lands on disk ---


def _create_manager(tmp_path: Path) -> ServicesManager:
    manager = make_manager(tmp_path / "services")
    manager.compose_file_manager.yml = {
        "services": {"nginx-proxy": {"networks": ["frontend-network"]}},
        "networks": {"frontend-network": {"ipam": {"config": [{"subnet": "10.0.0.0/24"}]}}},
    }
    return manager


class CreateHarness:
    """Every collaborator seam `create()` reaches through, mocked; nothing touches a daemon."""

    def __init__(self, stack: contextlib.ExitStack, tmp_path: Path, system: str, configured: bool):
        self.stack = stack
        enter = stack.enter_context

        self.fm_config = mock.MagicMock()
        self.fm_config.network.configured = configured
        self.fm_config.network.subnet_cidr = "10.5.0.0/24"
        self.fm_config.network.proxy_ip = "10.5.0.2"

        enter(mock.patch(f"{SERVICES_MODULE}.platform.system", return_value=system))
        enter(mock.patch(f"{SERVICES_MODULE}.CLI_DIR", tmp_path / "cli"))
        enter(mock.patch(f"{SERVICES_MODULE}.FMConfigManager.import_from_toml", return_value=self.fm_config))
        enter(mock.patch.object(ServicesManager, "set_frappe_headers_conf"))
        enter(
            mock.patch(
                f"{SERVICES_MODULE}.random_password_generate",
                side_effect=lambda **kw: "p" * kw["password_length"],
            )
        )
        self.host_run_cp = enter(mock.patch(f"{SERVICES_MODULE}.host_run_cp"))
        self.get_unix_groups = enter(mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 999}))
        self.detect_running_network = enter(mock.patch(f"{SERVICES_MODULE}.detect_running_network", return_value=None))
        self.get_docker_network_subnets = enter(
            mock.patch(f"{SERVICES_MODULE}.get_docker_network_subnets", return_value=["10.0.0.0/24"])
        )
        self.find_available_subnet = enter(
            mock.patch(f"{SERVICES_MODULE}.find_available_subnet", return_value="10.7.0.0/24")
        )
        self.compute_network_config = enter(
            mock.patch(
                f"{SERVICES_MODULE}.compute_network_config",
                return_value={"subnet_cidr": "10.7.0.0/24", "proxy_ip": "10.7.0.2"},
            )
        )
        self.pick_proxy_ip = enter(mock.patch(f"{SERVICES_MODULE}.pick_proxy_ip", return_value="10.9.0.9"))

    def stub_generate_compose(self):
        return self.stack.enter_context(mock.patch.object(ServicesManager, "generate_compose"))


@contextlib.contextmanager
def create_harness(tmp_path: Path, *, system: str = "Linux", configured: bool = True):
    with contextlib.ExitStack() as stack:
        yield CreateHarness(stack, tmp_path, system, configured)


def test_create_refuses_while_the_datadir_is_parked(tmp_path):
    manager = _create_manager(tmp_path)
    manager.path.mkdir(parents=True, exist_ok=True)
    write_marker(manager.path, engine="mariadb", parked_to=manager.path / "parked")

    with create_harness(tmp_path), pytest.raises(typer.Exit):
        manager.create()

    assert not (manager.path / "mariadb" / "data").exists()


def test_create_lays_out_every_directory_the_stack_mounts(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path):
        manager.create()

    for folder in ("mariadb/conf", "mariadb/logs", "secrets", "nginx-proxy/certs", "nginx-proxy/confd"):
        assert (manager.path / folder).is_dir(), folder


def test_create_adds_a_host_data_dir_on_linux_but_not_on_darwin(tmp_path):
    linux = _create_manager(tmp_path / "linux")
    with create_harness(tmp_path / "linux", system="Linux"):
        linux.create()
    assert (linux.path / "mariadb" / "data").is_dir()

    darwin = _create_manager(tmp_path / "osx")
    with create_harness(tmp_path / "osx", system="Darwin"):
        darwin.create()
    assert not (darwin.path / "mariadb" / "data").exists()


def test_create_drops_the_explicit_container_user_on_darwin(tmp_path):
    """Docker Desktop maps uid/gid itself; a pinned user breaks the bind mounts."""
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path, system="Darwin"):
        manager.create()

    removed = [call.args[0] for call in manager.compose_file_manager.remove_container_user.call_args_list]
    assert removed == ["nginx-proxy", "mariadb", "postgres"]


def test_create_keeps_the_container_user_on_linux_and_puts_the_proxy_in_the_docker_group(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path, system="Linux") as harness:
        generate = harness.stub_generate_compose()
        manager.create()

    manager.compose_file_manager.remove_container_user.assert_not_called()
    users = generate.call_args.args[0]["user"]
    assert users["nginx-proxy"]["gid"] == 999
    assert users["mariadb"]["uid"] == os.getuid()
    assert users["mariadb"]["gid"] == os.getgid()


def test_create_gives_the_proxy_no_explicit_user_entry_on_darwin(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path, system="Darwin") as harness:
        generate = harness.stub_generate_compose()
        manager.create()

    assert set(generate.call_args.args[0]["user"]) == {"mariadb", "postgres"}
    harness.get_unix_groups.assert_not_called()


def test_create_refuses_to_continue_when_the_host_has_no_docker_group(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path, system="Linux") as harness:
        harness.get_unix_groups.return_value = {}
        with pytest.raises(ServicesException) as excinfo:
            manager.create()

    assert "docker group not found" in str(excinfo.value)


def test_create_seeds_both_database_secrets_and_registers_them_in_the_compose_file(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path):
        manager.create()

    db_password = manager.path / "secrets" / "db_password.txt"
    db_root_password = manager.path / "secrets" / "db_root_password.txt"
    assert len(db_password.read_text()) == 16
    assert len(db_root_password.read_text()) == 24
    manager.compose_file_manager.set_secret_file_path.assert_has_calls(
        [
            mock.call("db_password", str(db_password.absolute())),
            mock.call("db_root_password", str(db_root_password.absolute())),
        ]
    )
    manager.compose_file_manager.write_to_file.assert_called_once_with()


def test_create_seeds_the_mariadb_config_from_the_same_image_the_compose_file_runs(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path) as harness:
        manager.create()

    harness.host_run_cp.assert_called_once_with(
        image=MARIADB_IMAGE,
        source="/etc/mysql/.",
        destination=str((manager.path / "mariadb/conf").absolute()),
        docker=manager.docker_client,
    )


def test_create_fetches_the_mariadb_image_when_the_host_does_not_have_it(tmp_path):
    """This copy runs a throwaway container BEFORE the pull step that follows creation, and a
    container start no longer falls back to the registry. On a host with no images that left
    `fmx list` dying with "Unable to find image locally" and taking the half-made ~/frappe with
    it, on every retry."""
    manager = _create_manager(tmp_path)
    manager.docker_client.image_exists.return_value = False

    with create_harness(tmp_path):
        manager.create()

    manager.docker_client.pull.assert_called_once_with(MARIADB_IMAGE, stream=False)


def test_create_does_not_fetch_an_image_the_host_already_has(tmp_path):
    manager = _create_manager(tmp_path)
    manager.docker_client.image_exists.return_value = True

    with create_harness(tmp_path):
        manager.create()

    manager.docker_client.pull.assert_not_called()


def test_create_declares_the_root_password_as_a_secret_file_never_an_inline_env(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path) as harness:
        generate = harness.stub_generate_compose()
        manager.create()

    envs = generate.call_args.args[0]["environment"]["mariadb"]
    # S105: these are secret *file paths*, which is precisely the point of the assertion.
    assert envs["MYSQL_ROOT_PASSWORD_FILE"] == "/run/secrets/db_root_password"
    assert "MYSQL_ROOT_PASSWORD" not in envs
    assert envs["MYSQL_PASSWORD_FILE"] == "/run/secrets/db_password"


def test_create_pins_the_configured_subnet_and_proxy_ip_into_the_compose_yaml(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path, configured=True) as harness:
        manager.create()

    yml = manager.compose_file_manager.yml
    assert yml["networks"]["frontend-network"]["ipam"]["config"][0]["subnet"] == "10.5.0.0/24"
    nets = yml["services"]["nginx-proxy"]["networks"]
    assert nets["frontend-network"]["ipv4_address"] == "10.5.0.2"
    # an already configured network is never re-detected or re-allocated
    harness.detect_running_network.assert_not_called()
    harness.find_available_subnet.assert_not_called()


def test_pinning_the_proxy_ip_rewrites_a_list_of_networks_into_a_mapping(tmp_path):
    """The template lists networks by name; a static IP needs the mapping form, and the other
    networks the proxy is on must survive the rewrite."""
    manager = _create_manager(tmp_path)
    manager.compose_file_manager.yml["services"]["nginx-proxy"]["networks"] = [
        "frontend-network",
        "backend-network",
    ]

    with create_harness(tmp_path):
        manager.create()

    nets = manager.compose_file_manager.yml["services"]["nginx-proxy"]["networks"]
    assert nets["backend-network"] == {}
    assert nets["frontend-network"] == {"ipv4_address": "10.5.0.2"}


def test_pinning_the_proxy_ip_keeps_the_other_settings_on_an_existing_network_entry(tmp_path):
    manager = _create_manager(tmp_path)
    manager.compose_file_manager.yml["services"]["nginx-proxy"]["networks"] = {
        "frontend-network": {"aliases": ["proxy"]},
    }

    with create_harness(tmp_path):
        manager.create()

    entry = manager.compose_file_manager.yml["services"]["nginx-proxy"]["networks"]
    assert entry["frontend-network"] == {"aliases": ["proxy"], "ipv4_address": "10.5.0.2"}


def test_a_proxy_with_no_networks_key_at_all_still_gets_its_static_ip(tmp_path):
    manager = _create_manager(tmp_path)
    del manager.compose_file_manager.yml["services"]["nginx-proxy"]["networks"]

    with create_harness(tmp_path):
        manager.create()

    nets = manager.compose_file_manager.yml["services"]["nginx-proxy"]["networks"]
    assert nets == {"frontend-network": {"ipv4_address": "10.5.0.2"}}


def test_a_network_entry_that_is_not_a_mapping_is_replaced_rather_than_crashed_on(tmp_path):
    manager = _create_manager(tmp_path)
    manager.compose_file_manager.yml["services"]["nginx-proxy"]["networks"] = {
        "frontend-network": None,
    }

    with create_harness(tmp_path):
        manager.create()

    nets = manager.compose_file_manager.yml["services"]["nginx-proxy"]["networks"]
    assert nets["frontend-network"] == {"ipv4_address": "10.5.0.2"}


def test_a_compose_file_with_no_frontend_network_block_does_not_abort_the_creation(tmp_path):
    """The subnet write is best-effort: a template without that block must still install."""
    manager = _create_manager(tmp_path)
    manager.compose_file_manager.yml["networks"] = {}

    with create_harness(tmp_path):
        manager.create()

    assert (manager.path / "secrets" / "db_password.txt").exists()


def test_a_compose_file_with_no_proxy_service_does_not_abort_the_creation(tmp_path):
    manager = _create_manager(tmp_path)
    manager.compose_file_manager.yml["services"] = {}

    with create_harness(tmp_path):
        manager.create()

    assert (manager.path / "secrets" / "db_root_password.txt").exists()


def test_create_reuses_an_already_running_network_instead_of_allocating_a_new_subnet(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path, configured=False) as harness:
        harness.detect_running_network.return_value = {"subnet_cidr": "10.9.0.0/24", "proxy_ip": "10.9.0.5"}
        manager.create()

    assert harness.fm_config.network.subnet_cidr == "10.9.0.0/24"
    assert harness.fm_config.network.proxy_ip == "10.9.0.5"
    harness.fm_config.export_to_toml.assert_called_once_with()
    harness.find_available_subnet.assert_not_called()


def test_a_running_network_with_no_attached_proxy_gets_a_free_ip_rather_than_an_empty_one(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path, configured=False) as harness:
        harness.detect_running_network.return_value = {"subnet_cidr": "10.9.0.0/24", "proxy_ip": None}
        manager.create()

    harness.pick_proxy_ip.assert_called_once_with("10.9.0.0/24", "fm-frontend-network")
    assert harness.fm_config.network.proxy_ip == "10.9.0.9"


def test_create_allocates_a_free_subnet_when_no_network_is_running(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path, configured=False) as harness:
        manager.create()

    harness.find_available_subnet.assert_called_once_with(["10.0.0.0/24"])
    harness.compute_network_config.assert_called_once_with("10.7.0.0/24", "fm-frontend-network")
    assert harness.fm_config.network.subnet_cidr == "10.7.0.0/24"
    assert harness.fm_config.network.proxy_ip == "10.7.0.2"
    harness.fm_config.export_to_toml.assert_called_once_with()


def test_create_moves_the_old_stack_aside_when_a_backup_is_asked_for(tmp_path):
    manager = _create_manager(tmp_path)
    manager.path.mkdir(parents=True)
    (manager.path / "old-marker").write_text("keep me")

    with create_harness(tmp_path):
        manager.create(backup=True)

    backups = list((tmp_path / "cli" / "backups").iterdir())
    assert len(backups) == 1
    assert backups[0].name.startswith("services_")
    assert (backups[0] / "old-marker").read_text() == "keep me"


def test_create_wipes_the_old_stack_when_no_backup_is_asked_for(tmp_path):
    manager = _create_manager(tmp_path)
    manager.path.mkdir(parents=True)
    (manager.path / "old-marker").write_text("gone")

    with create_harness(tmp_path):
        manager.create(backup=False)

    assert not (manager.path / "old-marker").exists()
    assert not (tmp_path / "cli" / "backups").exists()


def test_a_clean_install_tears_down_previous_containers_and_volumes(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path):
        manager.create(clean_install=True)

    manager.docker_client.compose.down.assert_called_once_with(
        remove_orphans=True, timeout=10, volumes=True, stream=False
    )


def test_a_non_clean_install_leaves_existing_containers_and_volumes_alone(tmp_path):
    manager = _create_manager(tmp_path)

    with create_harness(tmp_path):
        manager.create(clean_install=False)

    manager.docker_client.compose.down.assert_not_called()


def test_create_fails_loudly_when_a_required_directory_cannot_be_made(tmp_path):
    manager = _create_manager(tmp_path)
    real_mkdir = Path.mkdir

    def refuse_everything_below_the_root(self, *args, **kwargs):
        if self != manager.path:
            raise PermissionError("read-only fs")
        return real_mkdir(self, *args, **kwargs)

    with (
        create_harness(tmp_path),
        mock.patch.object(Path, "mkdir", refuse_everything_below_the_root),
        pytest.raises(ServicesNotCreated) as excinfo,
    ):
        manager.create()

    assert "Failed to create global services required dir" in str(excinfo.value)
    assert "read-only fs" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, PermissionError)


def test_a_failed_compose_generation_names_the_underlying_cause(tmp_path):
    """The user could not tell a permission error from a missing template: the bound `e` was
    never interpolated and the chain was dropped."""
    manager = make_manager(tmp_path)
    cause = PermissionError("read-only fs")
    manager.compose_file_manager.with_envs.side_effect = cause

    with pytest.raises(ServicesNotCreated) as excinfo:
        manager.generate_compose({"environment": {"mariadb": {"A": "1"}}})

    assert "read-only fs" in str(excinfo.value)
    assert excinfo.value.__cause__ is cause


class TestProxyAddressConflict:
    """Docker gives the lowest free address to whatever joins first, so a proxy that was down for
    a moment loses its pinned address to a bench container and then refuses to start -- taking
    every site on the host to 000, with only a bare `Address already in use` to go on."""

    def _manager(self, tmp_path, holder):
        manager = make_manager(tmp_path)
        manager.free_pinned_proxy_address = mock.Mock(return_value=holder)
        manager.reattach_to_frontend = mock.Mock()
        manager.wait_for_database_services = mock.MagicMock()
        return manager

    def test_the_intruder_is_reattached_only_after_the_proxy_has_claimed_its_address(self, tmp_path):
        """Reconnecting before the start hands the SAME address straight back, because it is the
        lowest free one again."""
        manager = self._manager(tmp_path, "fm__shop__frappe")
        order = []
        manager.docker_client.compose.up.side_effect = lambda **_: order.append("up")
        manager.reattach_to_frontend.side_effect = lambda c: order.append("reattach")

        manager.start_service()

        assert order == ["up", "reattach"]

    def test_a_failed_start_still_puts_the_intruder_back_on_the_network(self, tmp_path):
        """A bench container left off the shared network is worse than the clash it was moved for."""
        manager = self._manager(tmp_path, "fm__shop__frappe")
        manager.docker_client.compose.up.side_effect = RuntimeError("boom")

        with pytest.raises(RuntimeError):
            manager.start_service()

        manager.reattach_to_frontend.assert_called_once_with("fm__shop__frappe")

    def test_nothing_is_reattached_when_no_container_had_to_move(self, tmp_path):
        manager = self._manager(tmp_path, None)

        manager.start_service()

        manager.reattach_to_frontend.assert_called_once_with(None)

    def test_an_unrelated_failure_is_not_explained_as_an_address_conflict(self, tmp_path):
        manager = make_manager(tmp_path)
        manager.output = mock.Mock()

        manager._explain_address_conflict(RuntimeError("no such image"))

        manager.output.display_error.assert_not_called()

    def test_an_address_conflict_names_the_address_and_what_holds_it(self, tmp_path):
        """Docker's own text names neither, while every site is down."""
        manager = make_manager(tmp_path)
        manager.output = mock.Mock()
        manager._container_on_address = mock.Mock(return_value="fm__shop__frappe")
        with mock.patch(
            "frappe_manager.services_manager.services.FMConfigManager.import_from_toml"
        ) as fm_config:
            fm_config.return_value.network.proxy_ip = "10.1.0.2"

            manager._explain_address_conflict(RuntimeError("Address already in use"))

        message = manager.output.display_error.call_args[0][0]
        assert "10.1.0.2" in message
        assert "fm__shop__frappe" in message


class TestDisplacedContainerAliases:
    def test_the_container_comes_back_with_the_aliases_it_was_detached_with(self, tmp_path):
        """`docker network connect` with no --alias reattaches with an EMPTY alias list, dropping
        the compose service alias until something recreates the container."""
        manager = make_manager(tmp_path)
        manager.output = mock.Mock()
        manager._displaced_aliases = ["fm__shop__nginx", "nginx"]

        with mock.patch("frappe_manager.utils.docker.run_command_with_exit_code") as run:
            manager.reattach_to_frontend("fm__shop__nginx")

        command = run.call_args[0][0]
        assert command[:3] == ["docker", "network", "connect"]
        assert command.count("--alias") == 2
        assert "nginx" in command and command[-1] == "fm__shop__nginx"

    def test_a_container_that_had_no_aliases_is_reconnected_plainly(self, tmp_path):
        manager = make_manager(tmp_path)
        manager.output = mock.Mock()
        manager._displaced_aliases = []

        with mock.patch("frappe_manager.utils.docker.run_command_with_exit_code") as run:
            manager.reattach_to_frontend("squat")

        assert run.call_args[0][0] == ["docker", "network", "connect", "fm-frontend-network", "squat"]


# --- sync_proxy_gid(): the isolated unit, below entrypoint_checks' own hook tests above ---


def test_sync_proxy_gid_corrects_a_stale_gid(tmp_path):
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_user.return_value = "1001:111"

    with _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        result = manager.sync_proxy_gid()

    assert result == (111, 112)
    manager.compose_file_manager.set_user.assert_called_once_with("nginx-proxy", "1001", 112)
    manager.compose_file_manager.write_to_file.assert_called_once_with()


def test_sync_proxy_gid_leaves_a_correct_gid_untouched(tmp_path):
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_user.return_value = "1001:112"

    with _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        result = manager.sync_proxy_gid()

    assert result is None
    manager.compose_file_manager.set_user.assert_not_called()
    manager.compose_file_manager.write_to_file.assert_not_called()


def test_sync_proxy_gid_falls_back_sanely_with_no_live_docker_group(tmp_path):
    """A host whose docker group has vanished gets no rewrite: a stale gid on disk is no worse
    a guess than one derived from a group that no longer exists."""
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_user.return_value = "1001:111"

    with _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={}):
        result = manager.sync_proxy_gid()

    assert result is None
    manager.compose_file_manager.set_user.assert_not_called()
    manager.compose_file_manager.write_to_file.assert_not_called()


def test_sync_proxy_gid_is_a_noop_on_darwin(tmp_path):
    """Docker Desktop maps uid/gid itself; nginx-proxy never carries an explicit user there."""
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_user.return_value = "1001:111"

    with (
        mock.patch(f"{SERVICES_MODULE}.platform.system", return_value="Darwin"),
        mock.patch(f"{SERVICES_MODULE}.get_unix_groups") as get_unix_groups,
    ):
        result = manager.sync_proxy_gid()

    assert result is None
    get_unix_groups.assert_not_called()
    manager.compose_file_manager.set_user.assert_not_called()


def test_sync_proxy_gid_is_a_noop_when_the_compose_file_has_no_user_key_yet(tmp_path):
    manager = make_manager(tmp_path)
    manager.compose_file_manager.get_user.return_value = None

    with mock.patch(f"{SERVICES_MODULE}.get_unix_groups") as get_unix_groups:
        result = manager.sync_proxy_gid()

    assert result is None
    get_unix_groups.assert_not_called()


def _write_real_proxy_compose(tmp_path: Path, user: str) -> Path:
    path = tmp_path / "docker-compose.yml"
    path.write_text(f'services:\n  nginx-proxy:\n    image: nginx\n    user: "{user}"\n')
    return path


def test_sync_proxy_gid_leaves_the_real_file_byte_identical_when_already_correct(tmp_path):
    """The isolated unit above proves the decision through a mock; this proves it against an
    actual file, which is the thing `fmx services info --json`'s proxy section and every
    operator's `cat docker-compose.yml` actually read."""
    from frappe_manager.docker.compose_file import ComposeFile

    compose_path = _write_real_proxy_compose(tmp_path, "1001:112")
    before = compose_path.read_bytes()

    manager = ServicesManager(path=tmp_path, output_handler=mock.MagicMock())
    manager.compose_file_manager = ComposeFile(compose_path)

    with _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        result = manager.sync_proxy_gid()

    assert result is None
    assert compose_path.read_bytes() == before


def test_sync_proxy_gid_corrects_the_real_file_on_a_stale_gid(tmp_path):
    from frappe_manager.docker.compose_file import ComposeFile

    compose_path = _write_real_proxy_compose(tmp_path, "1001:111")

    manager = ServicesManager(path=tmp_path, output_handler=mock.MagicMock())
    manager.compose_file_manager = ComposeFile(compose_path)

    with _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        result = manager.sync_proxy_gid()

    assert result == (111, 112)
    assert manager.compose_file_manager.get_user("nginx-proxy") == "1001:112"
    assert "1001:112" in compose_path.read_text()


# --- proxy_docker_gid_mismatch(): the `fmx services info` leftovers backstop ---


def test_proxy_docker_gid_mismatch_reports_drift_between_the_container_and_the_host(tmp_path):
    manager = make_manager(tmp_path)
    manager.docker_client.container_user.return_value = "1001:111"

    with _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        result = manager.proxy_docker_gid_mismatch()

    assert result == (111, 112)
    manager.docker_client.container_user.assert_called_once_with("fm-nginx-proxy")


def test_proxy_docker_gid_mismatch_is_none_when_they_agree(tmp_path):
    """Not a sometime-false-positive: the exact state a successful self-heal leaves behind."""
    manager = make_manager(tmp_path)
    manager.docker_client.container_user.return_value = "1001:112"

    with _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        assert manager.proxy_docker_gid_mismatch() is None


def test_proxy_docker_gid_mismatch_is_none_on_darwin(tmp_path):
    manager = make_manager(tmp_path)

    with (
        mock.patch(f"{SERVICES_MODULE}.platform.system", return_value="Darwin"),
        mock.patch(f"{SERVICES_MODULE}.get_unix_groups") as get_unix_groups,
    ):
        assert manager.proxy_docker_gid_mismatch() is None

    get_unix_groups.assert_not_called()


def test_proxy_docker_gid_mismatch_is_none_with_no_live_docker_group(tmp_path):
    manager = make_manager(tmp_path)

    with _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={}):
        assert manager.proxy_docker_gid_mismatch() is None

    manager.docker_client.container_user.assert_not_called()


def test_proxy_docker_gid_mismatch_is_none_when_the_proxy_container_is_absent(tmp_path):
    manager = make_manager(tmp_path, containers={"mariadb": "fm-mariadb"})

    with _on_linux(), mock.patch(f"{SERVICES_MODULE}.get_unix_groups", return_value={"docker": 112}):
        assert manager.proxy_docker_gid_mismatch() is None

    manager.docker_client.container_user.assert_not_called()
