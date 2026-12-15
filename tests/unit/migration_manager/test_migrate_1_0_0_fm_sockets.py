"""A bench created before 0.19.0.dev0 never gained the shared `/fm-sockets` volume, and nothing
backfills it: the 1.0.0 migration gives it the exact shape a bench created today has.
"""

from unittest.mock import MagicMock

import pytest
from ruamel.yaml import YAML

from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

COMPOSE_WITHOUT_SOCKETS = """services:
  frappe:
    image: frappe:1
    volumes:
      - ./workspace:/workspace
  nginx:
    image: nginx:1
  socketio:
    image: frappe:1
    volumes:
      - ./workspace:/workspace
  schedule:
    image: frappe:1
    volumes:
      - ./workspace:/workspace
  redis-cache:
    image: redis:8-alpine
    volumes:
      - redis-cache-data:/data

volumes:
  redis-cache-data:
    name: fm__shop_localhost__redis-cache-data
"""


@pytest.fixture
def step():
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor, no backups
    migration.output = MagicMock()
    migration.backup_manager = MagicMock()
    return migration


def _bench(tmp_path, text: str = COMPOSE_WITHOUT_SOCKETS):
    path = tmp_path / "docker-compose.yml"
    path.write_text(text)
    bench = MagicMock()
    bench.path = tmp_path
    bench.name = "shop.localhost"
    return bench, path


def _load(path):
    return YAML().load(path.read_text())


def test_missing_volume_and_mounts_are_backfilled(step, tmp_path):
    bench, path = _bench(tmp_path)

    step._add_fm_sockets_volume(bench)

    doc = _load(path)
    assert doc["volumes"]["fm-sockets"]["name"] == "fm__shop_localhost__fm-sockets"
    for service in ("frappe", "socketio", "schedule"):
        assert "fm-sockets:/fm-sockets" in doc["services"][service]["volumes"]


def test_a_bench_that_already_has_it_is_untouched(step, tmp_path):
    """Re-running the step on an already-healed bench changes nothing, byte for byte."""
    bench, path = _bench(tmp_path)
    step._add_fm_sockets_volume(bench)
    first = path.read_text()

    step._add_fm_sockets_volume(bench)

    assert path.read_text() == first
    step.backup_manager.backup.assert_called_once()


def test_other_services_and_volumes_are_undisturbed(step, tmp_path):
    bench, path = _bench(tmp_path)

    step._add_fm_sockets_volume(bench)

    doc = _load(path)
    assert set(doc["services"]) == {"frappe", "nginx", "socketio", "schedule", "redis-cache"}
    assert "fm-sockets:/fm-sockets" not in doc["services"]["nginx"].get("volumes", [])
    assert doc["volumes"]["redis-cache-data"]["name"] == "fm__shop_localhost__redis-cache-data"
    assert doc["services"]["redis-cache"]["volumes"] == ["redis-cache-data:/data"]


def test_a_bench_with_no_compose_file_is_skipped(step, tmp_path):
    bench = MagicMock()
    bench.path = tmp_path
    bench.name = "shop.localhost"

    step._add_fm_sockets_volume(bench)

    step.backup_manager.backup.assert_not_called()
    assert not (tmp_path / "docker-compose.yml").exists()


def test_the_flow_socket_gets_a_volume_on_the_containers_that_dial_it(step, tmp_path):
    """Measured in frappe's own source: `frappe.flow.triggers.fire` is enqueued from the
    doc_events hook and from the scheduler, its docstring says "Worker:", and it reaches
    `agent.run` -> `new_session` -> `flow_server()` -> `DaemonClient.for_site()` -- the socket.
    So a worker really does dial it, and the volume has to be shared, not per-container.
    socketio is node and never reaches it."""
    bench, path = _bench(tmp_path)

    step._add_fm_sockets_volume(bench)

    doc = _load(path)
    mount = "fm-flow:/workspace/frappe-bench/flow-server"
    assert doc["volumes"]["fm-flow"]["name"] == "fm__shop_localhost__fm-flow"
    assert mount in doc["services"]["frappe"]["volumes"]
    assert mount in doc["services"]["schedule"]["volumes"]
    assert mount not in doc["services"]["socketio"].get("volumes", [])
