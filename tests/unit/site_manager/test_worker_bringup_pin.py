"""Pin the shared mechanism every bring-up path (`fm start`, worker autostart, adding a site,
`fm update`'s lighter recreate arm, `fm telemetry enable/disable`) now calls before running
`compose up` against an EXISTING workers compose: the worker image is always re-derived from
the bench's RECORD -- `deployments.in_progress.pinned_image` while a switch is open, else
`deployments.current.app_image` -- never trusted off the file on disk, and never taken as an
explicit parameter: `pin_workers_to_current_deployment` is the only writer of the workers
compose's `image:`, for both a deploy's own re-pin and a bring-up's re-affirmation.

Before this fix, a stale file pin (left behind by a failed rolling swap, or by an `fm ssl add`
that pinned without bringing up) survived untouched until the next `compose up` recreated the
workers onto it -- silently, with exit 0 and no warning. These tests write that stale pin to a
REAL compose file and prove a re-pin overrides it with the record, including a park still open.
"""

from types import SimpleNamespace

from frappe_manager.docker.compose_file import ComposeFile
from frappe_manager.site_manager.bench_config import BenchRuntime
from frappe_manager.site_manager.modules.deploy_orchestrator import pin_workers_to_current_deployment

CURRENT_IMAGE = "registry.example/app:current"
CURRENT_NGINX_IMAGE = "registry.example/app-nginx:current"
TARGET_IMAGE = "registry.example/app:target"
TARGET_NGINX_IMAGE = "registry.example/app-nginx:target"

#: A stale pin: what a failed rolling swap or a pin-only `fm ssl add` could plausibly leave on
#: disk while `deployments.current` (and the web tier) has already moved on.
WORKERS_COMPOSE = """\
services:
  short-worker:
    image: registry.example/app:stale
    volumes:
      - fm-sockets:/fm-sockets
  long-worker:
    image: registry.example/app:stale
    volumes:
      - fm-sockets:/fm-sockets
volumes:
  fm-sockets:
"""


def _workers(tmp_path, app_image=CURRENT_IMAGE, nginx_image=CURRENT_NGINX_IMAGE, in_progress=None):
    """A `BenchWorkers`-shaped double: a REAL workers compose file carrying the stale pin above,
    plus a bench_config recording `app_image` as the bench's CURRENT deployment (and `in_progress`,
    when a test is simulating an open park)."""
    path = tmp_path / "docker-compose.workers.yml"
    path.write_text(WORKERS_COMPOSE)
    cfm = ComposeFile(path)
    bench_config = SimpleNamespace(
        runtime=BenchRuntime.image,
        base_image=None,
        deployments=SimpleNamespace(
            current=SimpleNamespace(app_image=app_image, nginx_image=nginx_image),
            in_progress=in_progress,
        ),
        sites=None,
        site_names=["s.localhost"],
    )
    workers = SimpleNamespace(
        compose_path=path,
        compose_file_manager=cfm,
        bench=SimpleNamespace(bench_config=bench_config),
    )
    return workers, cfm


def _in_progress(pinned_image, pinned_nginx_image):
    """A minimal `InProgressDeploy`-shaped double exposing just the two properties
    `pin_workers_to_current_deployment` reads -- `app_image`/`worker_pin_set` are the real
    model's own mechanics for computing them, not this function's concern."""
    return SimpleNamespace(pinned_image=pinned_image, pinned_nginx_image=pinned_nginx_image)


class TestPinWorkersToCurrentDeployment:
    def test_a_stale_file_pin_is_overridden_by_the_recorded_deployment(self, tmp_path):
        workers, cfm = _workers(tmp_path)
        pinned = pin_workers_to_current_deployment(workers)
        assert set(pinned) == {"short-worker", "long-worker"}
        assert cfm.yml["services"]["short-worker"]["image"] == CURRENT_IMAGE
        assert cfm.yml["services"]["long-worker"]["image"] == CURRENT_IMAGE

    def test_the_persisted_file_a_bring_up_compose_up_would_read_is_also_corrected(self, tmp_path):
        """The literal bug: a bring-up `compose up` reads the FILE, not the in-memory object.
        Re-read a fresh `ComposeFile` off disk, exactly as a later process would."""
        workers, _ = _workers(tmp_path)
        pin_workers_to_current_deployment(workers)
        reread = ComposeFile(workers.compose_path)
        assert reread.yml["services"]["short-worker"]["image"] == CURRENT_IMAGE
        assert reread.yml["services"]["long-worker"]["image"] == CURRENT_IMAGE

    def test_no_workers_compose_is_a_noop(self, tmp_path):
        workers, _ = _workers(tmp_path)
        workers.compose_path.unlink()
        assert pin_workers_to_current_deployment(workers) == []

    def test_no_worker_services_is_a_noop(self, tmp_path):
        path = tmp_path / "docker-compose.workers.yml"
        path.write_text("services: {}\n")
        workers = SimpleNamespace(
            compose_path=path,
            compose_file_manager=ComposeFile(path),
            bench=SimpleNamespace(
                bench_config=SimpleNamespace(
                    runtime=BenchRuntime.image,
                    base_image=None,
                    deployments=SimpleNamespace(
                        current=SimpleNamespace(app_image=CURRENT_IMAGE, nginx_image=CURRENT_NGINX_IMAGE),
                        in_progress=None,
                    ),
                    sites=None,
                    site_names=["s.localhost"],
                )
            ),
        )
        assert pin_workers_to_current_deployment(workers) == []

    def test_a_bench_less_double_no_ops_before_touching_bench_config(self, tmp_path):
        """`workers.compose_path.exists()` is checked BEFORE `workers.bench` is ever read, so a
        double with no `.bench` at all (as some callers' tests use) still just no-ops."""
        workers = SimpleNamespace(compose_path=tmp_path / "missing.yml")
        assert pin_workers_to_current_deployment(workers) == []

    def test_an_open_park_wins_over_the_recorded_deployment(self, tmp_path):
        """A switch records its target onto `in_progress` BEFORE pinning
        (`DeployOrchestrator._pin_workers`); a bring-up re-affirmation reads the SAME record, so
        it must follow the park's target too, not fight it back onto `current`."""
        workers, cfm = _workers(
            tmp_path, in_progress=_in_progress(TARGET_IMAGE, TARGET_NGINX_IMAGE)
        )
        pin_workers_to_current_deployment(workers)
        assert cfm.yml["services"]["short-worker"]["image"] == TARGET_IMAGE
        assert cfm.yml["services"]["long-worker"]["image"] == TARGET_IMAGE

    def test_an_open_park_reverted_to_the_old_image_wins_too(self, tmp_path):
        """Symmetric case: an abort recorded a divergence BACK to the pre-switch image while the
        park itself survives (schema moved) -- the bring-up re-affirmation must follow that
        reverted pin, not the switch's still-open target."""
        workers, cfm = _workers(
            tmp_path, in_progress=_in_progress(CURRENT_IMAGE, CURRENT_NGINX_IMAGE)
        )
        pin_workers_to_current_deployment(workers)
        assert cfm.yml["services"]["short-worker"]["image"] == CURRENT_IMAGE
        assert cfm.yml["services"]["long-worker"]["image"] == CURRENT_IMAGE
