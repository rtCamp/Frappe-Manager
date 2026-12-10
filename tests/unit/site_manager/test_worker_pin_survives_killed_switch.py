"""S11 (e2e) reported `docker-compose.workers.yml pins workers to: , wanted ...` after a
switch killed mid-migrate -- an empty image on disk. Root-caused by running the REAL pipeline
(`DeployOrchestrator.deploy`, `BenchWorkers.generate_compose`, a real `ComposeFile`) in a
subprocess and SIGKILLing it the moment the one-shot migrate container would start, the same
shape the e2e case uses: the file was NEVER empty. `_pin_workers` (the one writer, see
`pin_workers_to_current_deployment`) always runs, and writes, before `_migrate` -- a real
SIGKILL lands after that write every time. The e2e failure was the case's OWN assertion: its
`sed` pattern required a quoted `image: "ref"`, but a freshly assigned image has no character
forcing ruamel's round-trip dumper to quote it, so the file read `image: ref` and the pattern
silently matched nothing instead of the real value.

These tests pin the production guarantee directly, end to end, so a future refactor that
reorders `_pin_workers` relative to `_migrate` (or changes how it derives the image) is caught
here rather than only in a 160s e2e case: the workers compose is never empty mid-migrate, and
a subsequent rollback (`--previous`) re-pins it to whatever the bench goes back to serving.
"""

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

OLD_IMAGE = "registry.example/app:old"
OLD_NGINX_IMAGE = "registry.example/app-nginx:old"
NEW_IMAGE = "registry.example/app:new"
NEW_NGINX_IMAGE = "registry.example/app-nginx:old"  # schema-diff image reuses the companion

REPO_ROOT = Path(__file__).resolve().parents[3]

# A standalone script (not importable test helpers): it must run as its OWN process so a real
# SIGKILL from the test can land on it without taking the test runner down too. Builds a real
# bench directory + BenchConfig + DeployOrchestrator, mocks only what would otherwise need a
# live daemon or a frappe container (fetch, boot check, drain, backup, hooks, health), and lets
# every compose write run for real. `_migrate` blocks forever after marking a file so the
# parent knows the SAME moment the e2e case's `_s_wait_for_oneoff_migrate` would fire.
_DRIVER = """
import sys
sys.path.insert(0, {repo_root!r})
from pathlib import Path
from unittest.mock import MagicMock

from frappe_manager.output_manager.globals import set_global_output_handler
set_global_output_handler(MagicMock())

from frappe_manager.site_manager.bench_config import (
    BenchConfig, BenchRuntime, Deployment, Deployments, FMBenchEnvType,
    RestartPolicyEnum, SwitchConfig, WorkersConfig,
)
from frappe_manager.site_manager.modules.bench_workers import BenchWorkers
from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator

bench_path = Path({bench_path!r})
config_dir = bench_path / "workspace" / "frappe-bench" / "config"
config_dir.mkdir(parents=True, exist_ok=True)
(bench_path / "workspace" / "frappe-bench" / "logs").mkdir(parents=True, exist_ok=True)
for name in ("long-worker", "short-worker"):
    (config_dir / f"frappe-bench-frappe-{{name}}.workers.fm.supervisor.conf").write_text("x")

config = BenchConfig(
    name="mybench",
    developer_mode=False,
    admin_tools=False,
    environment_type=FMBenchEnvType.dev,
    runtime=BenchRuntime.image,
    image={old_image!r},
    root_path=str(bench_path / "bench_config.toml"),
    sites={{}},
    switch=SwitchConfig(migrate=True),
    workers=WorkersConfig(),
    deployments=Deployments(
        current=Deployment(
            app_image={old_image!r}, nginx_image={old_nginx!r},
            deployed_at="t0", migrate_status="migrated",
        )
    ),
    restart_policy=RestartPolicyEnum.no,
)

bench = MagicMock()
bench.name = "mybench"
bench.site_name = "mybench.localhost"
bench.primary_domain = "mybench.localhost"
bench.domains = ["mybench.localhost"]
bench.path = bench_path
bench.bench_config = config
bench.docker_client = MagicMock()
bench.compose_file_manager = MagicMock()
bench.docker_ops = MagicMock()
bench.unmanaged_site_dirs = MagicMock(return_value=[])
bench.restart_workers_containers_services = MagicMock()

workers = BenchWorkers(bench, output_handler=MagicMock())
bench.workers = workers
workers.generate_compose(include_default_workers=True, include_custom_workers=True)

orch = DeployOrchestrator(bench, output_handler=MagicMock())
orch._resolve_nginx_image = MagicMock(side_effect=lambda img, explicit: explicit or {new_nginx!r})
orch._fetch_image = MagicMock()
orch.docker.run = MagicMock()
orch._snapshot_compose = MagicMock(return_value={{}})
orch._restore_compose = MagicMock()
orch.set_maintenance_mode = MagicMock()
orch.drain_workers = MagicMock(return_value=True)
orch._backup_all = MagicMock(side_effect=lambda backup_dir: {{s: bench_path / "dump.sql" for s in orch.sites}})
orch._frappe_running = MagicMock(return_value=True)
orch._run_host_hook = MagicMock()
orch._run_container_hook = MagicMock()
orch._refresh_apps_txt = MagicMock()

marker = bench_path / "migrate_started"

def _blocked_migrate(new_image):
    marker.write_text("1")
    import time as _time
    _time.sleep(300)
    return True

orch._migrate = _blocked_migrate
orch.deploy({new_image!r}, migrate_override=True)
"""


def _run_until_marker(tmp_path: Path, bench_path: Path, **fmt) -> subprocess.Popen:
    script = _DRIVER.format(repo_root=str(REPO_ROOT), bench_path=str(bench_path), **fmt)
    script_path = tmp_path / "driver.py"
    script_path.write_text(textwrap.dedent(script))
    proc = subprocess.Popen(  # noqa: S603 -- sys.executable + a script this test just wrote, no user input
        [sys.executable, str(script_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    marker = bench_path / "migrate_started"
    deadline = time.time() + 20
    while time.time() < deadline:
        if marker.exists():
            return proc
        if proc.poll() is not None:
            raise AssertionError(f"driver exited {proc.returncode} before reaching migrate:\n{proc.stdout.read()}")
        time.sleep(0.05)
    proc.kill()
    raise AssertionError(f"driver never reached migrate within 20s:\n{proc.stdout.read()}")


def _pinned_images(workers_compose: Path) -> set[str]:
    import re

    images = set()
    for line in workers_compose.read_text().splitlines():
        m = re.match(r'^\s*image:\s*"?([^"\s]+)"?\s*$', line)
        if m:
            images.add(m.group(1))
    return images


class TestWorkerPinSurvivesAKilledSwitch:
    def test_sigkill_mid_migrate_never_leaves_the_workers_compose_empty(self, tmp_path):
        """The exact S11 shape: SIGKILL the process the instant `_migrate` would have started
        (the one-shot migrate container already appeared, in the real pipeline) and read the
        workers compose back off disk -- it must already name the switch's target, never ''."""
        bench_path = tmp_path / "bench"
        proc = _run_until_marker(
            tmp_path, bench_path,
            old_image=OLD_IMAGE, old_nginx=OLD_NGINX_IMAGE,
            new_image=NEW_IMAGE, new_nginx=NEW_NGINX_IMAGE,
        )
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)

        workers_compose = bench_path / "docker-compose.workers.yml"
        assert _pinned_images(workers_compose) == {NEW_IMAGE}

    def test_a_rollback_after_the_kill_repins_to_what_the_bench_now_serves(self, tmp_path):
        """Once the killed switch's own on-disk state exists, a go-back run
        (`deploy(OLD_IMAGE, migrate_override=False)`, what `fmx switch --previous` resolves to)
        must re-pin the SAME workers compose to OLD_IMAGE -- the image the bench goes back to
        serving -- not leave it (or re-leave it) on the interrupted target, and not empty."""
        from unittest.mock import MagicMock

        bench_path = tmp_path / "bench"
        proc = _run_until_marker(
            tmp_path, bench_path,
            old_image=OLD_IMAGE, old_nginx=OLD_NGINX_IMAGE,
            new_image=NEW_IMAGE, new_nginx=NEW_NGINX_IMAGE,
        )
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)

        workers_compose = bench_path / "docker-compose.workers.yml"
        assert _pinned_images(workers_compose) == {NEW_IMAGE}, "setup: expected the kill to park on NEW_IMAGE"

        sys.path.insert(0, str(REPO_ROOT))
        from frappe_manager.output_manager.globals import set_global_output_handler

        set_global_output_handler(MagicMock())
        from frappe_manager.site_manager.bench_config import BenchConfig
        from frappe_manager.site_manager.modules.bench_workers import BenchWorkers
        from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator

        config = BenchConfig.import_from_toml(bench_path / "bench_config.toml")
        assert config.deployments.in_progress is not None, "setup: expected a surviving park"
        assert config.deployments.in_progress.app_image == NEW_IMAGE

        bench = MagicMock()
        bench.name = "mybench"
        bench.site_name = "mybench.localhost"
        bench.primary_domain = "mybench.localhost"
        bench.domains = ["mybench.localhost"]
        bench.path = bench_path
        bench.bench_config = config
        bench.docker_client = MagicMock()
        bench.compose_file_manager = MagicMock()
        bench.docker_ops = MagicMock()
        bench.unmanaged_site_dirs = MagicMock(return_value=[])
        bench.restart_workers_containers_services = MagicMock()
        bench.workers = BenchWorkers(bench, output_handler=MagicMock())

        orch = DeployOrchestrator(bench, output_handler=MagicMock())
        orch._resolve_nginx_image = MagicMock(side_effect=lambda img, explicit: explicit or OLD_NGINX_IMAGE)
        orch._fetch_image = MagicMock()
        orch.docker.run = MagicMock()
        orch._snapshot_compose = MagicMock(return_value={})
        orch._restore_compose = MagicMock()
        orch.set_maintenance_mode = MagicMock()
        orch.drain_workers = MagicMock(return_value=True)
        orch._backup_all = MagicMock(return_value={})
        orch._frappe_running = MagicMock(return_value=True)
        orch._run_host_hook = MagicMock()
        orch._run_container_hook = MagicMock()
        orch._refresh_apps_txt = MagicMock()
        orch._health_check = MagicMock(return_value=True)
        orch._rolling_swap = MagicMock()
        orch._up_workers = MagicMock()
        orch._ensure_nginx = MagicMock(return_value=(True, None))
        orch._install_new_apps = MagicMock(return_value=[])
        orch._apply_config_merges = MagicMock()
        orch.docker.compose.up = MagicMock()

        # "fmx switch mybench --previous": migrate=False always (deploy.py's own rollback
        # safety default), target is the park's `from_image`.
        orch.deploy(OLD_IMAGE, migrate_override=False)

        assert _pinned_images(workers_compose) == {OLD_IMAGE}
