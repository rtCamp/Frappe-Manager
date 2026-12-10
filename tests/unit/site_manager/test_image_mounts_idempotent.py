"""A workers re-pin (deploy/switch/rollback, bring-up) is image-only and idempotent.

`pin_workers_to_current_deployment` delegates to the compose_shape projection: the first pin
converts the mount-template shape (base image + wholesale ./workspace bind) to the app image +
data-only binds; later re-pins change ONLY the image tag -- no duplicated data binds, and any
user-added mount is preserved. Reads dedupe, so assertions inspect the raw compose yaml where
duplicates would actually be written. The candidate image comes from the bench's RECORD
(`deployments.current`), never a parameter: this is the single writer every caller -- deploy's
own re-pin and a bring-up's re-affirmation alike -- shares.
"""

from types import SimpleNamespace

from frappe_manager.docker import DockerVolumeMount, DockerVolumeType
from frappe_manager.docker.compose_file import ComposeFile
from frappe_manager.site_manager.bench_config import BenchRuntime
from frappe_manager.site_manager.modules.deploy_orchestrator import pin_workers_to_current_deployment

COMPOSE = """\
services:
  long-worker:
    image: base:1
    volumes:
      - fm-sockets:/fm-sockets
      - ./workspace:/workspace
volumes:
  fm-sockets:
"""


def _workers(tmp_path, site="s.localhost", sites=None, image="repo:t1", nginx_image="repo-nginx:t1"):
    """`sites` names the bench's recorded sites; the image-mode binds no longer vary with it
    (one whole-directory bind, not one per site). Defaults to `[site]`, the single-site bench.
    `deployments.current` carries the pin candidate -- mutate it in place to simulate a re-pin.
    """
    p = tmp_path / "docker-compose.workers.yml"
    p.write_text(COMPOSE)
    cfm = ComposeFile(p)
    cfg = SimpleNamespace(
        runtime=BenchRuntime.image,
        name=site,
        base_image=None,
        deployments=SimpleNamespace(
            in_progress=None,
            current=SimpleNamespace(app_image=image, nginx_image=nginx_image),
        ),
        sites=None,
        site_names=list(sites) if sites else [site],
        redis=None,
    )
    return SimpleNamespace(compose_path=p, compose_file_manager=cfm, bench=SimpleNamespace(bench_config=cfg))


def _repin(workers, image, nginx_image):
    """Simulate a later re-pin (deploy's own re-pin, or a bring-up) by advancing the record
    first, the same order `DeployOrchestrator._pin_workers` enforces on the real pipeline."""
    current = workers.bench.bench_config.deployments.current
    current.app_image = image
    current.nginx_image = nginx_image
    return pin_workers_to_current_deployment(workers)


def _raw(workers):
    return list(workers.compose_file_manager.yml["services"]["long-worker"]["volumes"])


def test_first_pin_converts_to_image_shape(tmp_path):
    w = _workers(tmp_path)
    pin_workers_to_current_deployment(w)

    assert w.compose_file_manager.yml["services"]["long-worker"]["image"] == "repo:t1"
    raw = _raw(w)
    assert "./workspace:/workspace" not in raw  # wholesale bind dropped
    assert "fm-sockets:/fm-sockets" in raw  # named volume kept
    assert "./workspace/frappe-bench/logs:/workspace/frappe-bench/logs" in raw
    assert len(raw) == len(set(raw))


def test_repin_is_image_only_and_preserves_user_mount(tmp_path):
    w = _workers(tmp_path)
    pin_workers_to_current_deployment(w)

    # user adds a custom mount for their convenience
    cfm = w.compose_file_manager
    vols = cfm.get_service_volumes("long-worker")
    vols.append(
        DockerVolumeMount(host="./mydata", container="/mydata", type=DockerVolumeType.bind, compose_path=w.compose_path)
    )
    cfm.set_service_volumes("long-worker", vols)
    before = sorted(_raw(w))

    _repin(w, "repo:t2", "repo-nginx:t2")  # deploy re-pin, record advances first

    assert cfm.yml["services"]["long-worker"]["image"] == "repo:t2"  # image changed
    after = _raw(w)
    assert sorted(after) == before  # volumes untouched
    assert any(v.endswith(":/mydata") for v in after)  # user mount preserved
    assert len(after) == len(set(after))  # no duplicated data binds


def test_multi_site_repin_preserves_a_user_mount(tmp_path):
    """Recorded sites 2..N do not change the shape (one whole-dir `sites/` bind, not one per
    site), so a re-pin rewrites only the managed binds: the user's own mount survives and the
    sites bind appears exactly once.
    """
    sites = ["a.localhost", "b.localhost"]
    w = _workers(tmp_path, sites=sites)
    pin_workers_to_current_deployment(w)

    cfm = w.compose_file_manager
    vols = cfm.get_service_volumes("long-worker")
    vols.append(
        DockerVolumeMount(host="./mydata", container="/mydata", type=DockerVolumeType.bind, compose_path=w.compose_path)
    )
    cfm.set_service_volumes("long-worker", vols)
    before = sorted(_raw(w))

    _repin(w, "repo:t2", "repo-nginx:t2")  # deploy re-pin, record advances first

    after = _raw(w)
    assert cfm.yml["services"]["long-worker"]["image"] == "repo:t2"
    assert sorted(after) == before  # volumes untouched
    assert any(v.endswith(":/mydata") for v in after)  # user mount preserved
    assert sum(v.endswith(":/workspace/frappe-bench/sites") for v in after) == 1
    assert len(after) == len(set(after))


def test_pin_noop_without_workers_compose(tmp_path):
    w = SimpleNamespace(compose_path=tmp_path / "missing.yml")
    pin_workers_to_current_deployment(w)  # must not raise, and must not touch `w.bench`
