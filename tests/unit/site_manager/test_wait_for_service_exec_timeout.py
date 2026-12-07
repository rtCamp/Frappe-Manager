"""`BenchSiteManager._wait_for_service` runs `wait-for-it -t {timeout}` through `docker compose
exec`. wait-for-it's own `-t` bounds its polling INSIDE the container; it does nothing for the
`docker compose exec` call that carries it there, which blocks indefinitely against a paused or
wedged mariadb/redis container -- the exact shape of the `proxy_confirm.py` bug this pins the
fix for. `docker_client.compose.exec` is a mock; nothing here touches Docker.
"""

import time
from unittest.mock import MagicMock

from frappe_manager.docker import DockerException, SubprocessOutput
from frappe_manager.site_manager.exceptions import BenchOperationWaitForRequiredServiceFailed
from frappe_manager.site_manager.modules import bench_site
from frappe_manager.site_manager.modules.bench_site import BenchSiteManager


def _manager() -> BenchSiteManager:
    """A BenchSiteManager with the REAL `_wait_for_service`/`_container_run`, stopped at the
    `docker_client.compose.exec` seam -- the same seam `test_reset_safety.py` stops at."""
    manager = object.__new__(BenchSiteManager)  # bypass __init__: no Docker, no services stack
    manager.bench_name = "shop"
    manager.output = MagicMock()
    manager.docker_client = MagicMock()
    return manager


def test_a_normal_read_passes_the_timeout_plus_margin_unchanged():
    """Previously `exec_timeout` never reached `compose.exec` at all; a normal (non-hanging) read
    must still return exactly what `compose.exec` answers."""
    manager = _manager()
    manager.docker_client.compose.exec.return_value = SubprocessOutput([], [], ["x is available after 0 seconds"], 0)

    result = manager._wait_for_service(host="db.example.com", port=5555, timeout=37)

    assert result.combined == ["x is available after 0 seconds"]
    assert manager.docker_client.compose.exec.call_args.kwargs["exec_timeout"] == 37 + bench_site.WAIT_FOR_IT_EXEC_TIMEOUT_MARGIN_SECONDS


def test_a_hung_exec_fails_within_the_bounded_timeout_instead_of_hanging_forever(monkeypatch):
    """Stand-in for `docker compose exec` into a paused service container: it sleeps for
    whatever `exec_timeout` reaches it, or 10s if none does at all (what happened before this
    fix). A regression that drops the forwarded timeout makes this test run for seconds instead
    of finishing well under the 1s asserted below."""
    monkeypatch.setattr(bench_site, "WAIT_FOR_IT_EXEC_TIMEOUT_MARGIN_SECONDS", 0.05)
    manager = _manager()

    def fake_exec(*args, exec_timeout=None, **kwargs):
        time.sleep(exec_timeout if exec_timeout is not None else 10.0)
        raise DockerException(["docker", "compose", "exec"], SubprocessOutput([], [], [], -9))

    manager.docker_client.compose.exec.side_effect = fake_exec

    start = time.monotonic()
    try:
        manager._wait_for_service(host="db.example.com", port=5555, timeout=0.1)
        raised = None
    except BenchOperationWaitForRequiredServiceFailed as e:
        raised = e
    elapsed = time.monotonic() - start

    assert raised is not None
    assert elapsed < 1.0
