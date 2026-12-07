"""`_apply_bench_compose_drift`: the bench-tier counterpart of `_apply_services_compose_drift`.

`_cap_container_logs(bench.path)` is the LAST compose write in `migrate_bench`, after
`_bump_admin_tools_adminer` and `_service_rename_bench` have already reconciled whatever THEY
each changed. A service that was up when the log cap landed drifts from its own file for good
unless something recreates it afterward -- measured on the e2e host (M3) as `adminer` re-drifting
after being recreated two steps earlier, and `mailpit` (never touched by anything else) drifting
for the first time. Only a RUNNING service is ever named to `compose up`: admin tools run
independent of the bench's own up/down state, so naming a stopped one would start it, turning a
tool (or a whole dev bench) back on for an operator who switched it off.
"""

from unittest.mock import MagicMock

from frappe_manager.docker import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

ADMIN_TOOLS_COMPOSE = (
    "services:\n"
    "  adminer:\n"
    "    image: adminer:5\n"
    "  mailpit:\n"
    "    image: axllent/mailpit:latest\n"
)


def _docker_exception() -> DockerException:
    return DockerException(
        ["docker", "compose", "up"],
        SubprocessOutput(stdout=[], stderr=["Cannot connect to the Docker daemon"], combined=[], exit_code=1),
    )


def _migration() -> MigrationV100:
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor needed here
    migration.output = MagicMock()
    return migration


def _bench(tmp_path, name="shop.localhost"):
    bench = MagicMock()
    bench.name = name
    bench.path = tmp_path
    return bench


def _patch_docker_clients(monkeypatch, running: list[str], declared_by_file: dict[str, list[str]]) -> dict[str, MagicMock]:
    """One client per compose FILENAME. `get_all_services_status` asks `docker compose ps`,
    which docker scopes by PROJECT (the bench directory), not by the `-f` file passed in -- a
    real bench's three compose files share one project, so EVERY client here sees the SAME
    `running` answer, the union across all three. `declared_services` (`config --services`) IS
    scoped to the `-f` file, so each client gets only its own file's declared list; that is what
    `_running_services` intersects the union against. Mocking `ps` per-file instead of as a
    shared union is exactly the shape that shipped broken (every `up` handed the WHOLE union,
    failing with `no such service` for whatever it did not own), so this harness never does that.
    """
    clients = {name: MagicMock() for name in declared_by_file}
    for name, client in clients.items():
        client.compose.get_all_services_status.return_value = [{"Service": service, "State": "running"} for service in running]
        client.compose.declared_services.return_value = declared_by_file[name]
    monkeypatch.setattr(migrate_mod, "DockerClient", lambda compose_file_path, output=None: clients[compose_file_path.name])
    return clients


def test_a_running_service_whose_compose_changed_is_recreated(tmp_path, monkeypatch):
    (tmp_path / "docker-compose.admin-tools.yml").write_text(ADMIN_TOOLS_COMPOSE)
    clients = _patch_docker_clients(
        monkeypatch, running=["adminer"], declared_by_file={"docker-compose.admin-tools.yml": ["adminer", "mailpit"]}
    )
    migration = _migration()

    migration._apply_bench_compose_drift(_bench(tmp_path))

    clients["docker-compose.admin-tools.yml"].compose.up.assert_called_once_with(
        services=["adminer"], detach=True, pull="never", stream=False
    )


def test_a_stopped_service_is_not_recreated(tmp_path, monkeypatch):
    """`adminer` and `mailpit` both exist in the compose file but neither is running -- the
    operator switched admin tools off, and this must not switch them back on."""
    (tmp_path / "docker-compose.admin-tools.yml").write_text(ADMIN_TOOLS_COMPOSE)
    clients = _patch_docker_clients(
        monkeypatch, running=[], declared_by_file={"docker-compose.admin-tools.yml": ["adminer", "mailpit"]}
    )
    migration = _migration()

    migration._apply_bench_compose_drift(_bench(tmp_path))

    clients["docker-compose.admin-tools.yml"].compose.up.assert_not_called()


def test_a_bench_with_no_compose_files_is_a_no_op(tmp_path, monkeypatch):
    client_cls = MagicMock()
    monkeypatch.setattr(migrate_mod, "DockerClient", client_cls)
    migration = _migration()

    migration._apply_bench_compose_drift(_bench(tmp_path))

    client_cls.assert_not_called()


def test_every_running_service_across_all_three_composes_is_reconciled(tmp_path, monkeypatch):
    (tmp_path / "docker-compose.yml").write_text("services:\n  frappe: {}\n")
    (tmp_path / "docker-compose.workers.yml").write_text("services:\n  long-worker: {}\n")
    (tmp_path / "docker-compose.admin-tools.yml").write_text(ADMIN_TOOLS_COMPOSE)
    clients = _patch_docker_clients(
        monkeypatch,
        running=["frappe", "mailpit"],
        declared_by_file={
            "docker-compose.yml": ["frappe"],
            "docker-compose.workers.yml": ["long-worker"],
            "docker-compose.admin-tools.yml": ["adminer", "mailpit"],
        },
    )
    migration = _migration()

    migration._apply_bench_compose_drift(_bench(tmp_path))

    clients["docker-compose.yml"].compose.up.assert_called_once_with(
        services=["frappe"], detach=True, pull="never", stream=False
    )
    clients["docker-compose.workers.yml"].compose.up.assert_not_called()
    clients["docker-compose.admin-tools.yml"].compose.up.assert_called_once_with(
        services=["mailpit"], detach=True, pull="never", stream=False
    )


def test_a_services_up_call_never_names_a_service_declared_in_a_different_file(tmp_path, monkeypatch):
    """The exact bug that shipped: `get_all_services_status` is scoped by PROJECT (the bench
    directory), not by the `-f` file passed in, so every one of a bench's three compose files
    sees the SAME union of running services -- here `adminer` and `long-worker` are both
    reported as running to the MAIN compose's client too. Without intersecting against what
    THIS file actually declares, `docker compose -f docker-compose.yml up frappe adminer
    long-worker` fails outright with `no such service: adminer`.
    """
    (tmp_path / "docker-compose.yml").write_text("services:\n  frappe: {}\n")
    (tmp_path / "docker-compose.workers.yml").write_text("services:\n  long-worker: {}\n")
    (tmp_path / "docker-compose.admin-tools.yml").write_text(ADMIN_TOOLS_COMPOSE)
    clients = _patch_docker_clients(
        monkeypatch,
        running=["frappe", "long-worker", "adminer"],
        declared_by_file={
            "docker-compose.yml": ["frappe"],
            "docker-compose.workers.yml": ["long-worker"],
            "docker-compose.admin-tools.yml": ["adminer", "mailpit"],
        },
    )
    migration = _migration()

    migration._apply_bench_compose_drift(_bench(tmp_path))

    clients["docker-compose.yml"].compose.up.assert_called_once_with(
        services=["frappe"], detach=True, pull="never", stream=False
    )
    clients["docker-compose.workers.yml"].compose.up.assert_called_once_with(
        services=["long-worker"], detach=True, pull="never", stream=False
    )
    clients["docker-compose.admin-tools.yml"].compose.up.assert_called_once_with(
        services=["adminer"], detach=True, pull="never", stream=False
    )


def test_a_recreate_failure_is_reported_and_does_not_raise(tmp_path, monkeypatch):
    """Best-effort, like every other recreate this migration runs: a schema migration failing
    outright over one container docker could not bring back is worse than leaving it stale for
    the operator to restart by hand."""
    (tmp_path / "docker-compose.admin-tools.yml").write_text(ADMIN_TOOLS_COMPOSE)
    clients = _patch_docker_clients(
        monkeypatch, running=["adminer"], declared_by_file={"docker-compose.admin-tools.yml": ["adminer", "mailpit"]}
    )
    clients["docker-compose.admin-tools.yml"].compose.up.side_effect = _docker_exception()
    migration = _migration()

    migration._apply_bench_compose_drift(_bench(tmp_path))  # must not raise

    migration.output.warning.assert_called_once()
