"""`InProgressDeploy.pinned_image`/`pinned_nginx_image` and `compose_shape.record_pin`: the two
pieces every writer of the workers compose's `image:` (`pin_workers_to_current_deployment`,
`generate_compose`) shares to derive a pin from the bench's record instead of a parameter.
"""

from types import SimpleNamespace

from frappe_manager.site_manager.bench_config import Deployment, Deployments, InProgressDeploy
from frappe_manager.site_manager.modules.compose_shape import record_pin

CURRENT_IMAGE = "registry.example/app:current"
CURRENT_NGINX_IMAGE = "registry.example/app-nginx:current"
TARGET_IMAGE = "registry.example/app:target"
TARGET_NGINX_IMAGE = "registry.example/app-nginx:target"


class TestPinnedImageFallback:
    def test_an_untouched_park_reads_as_the_switch_target(self):
        """Before the first pin -- or a record written before `worker_image` existed -- `pinned_image`
        is the switch's own target, matching what a fresh `_begin_in_progress` + the next pin
        would produce."""
        ip = InProgressDeploy(app_image=TARGET_IMAGE, nginx_image=TARGET_NGINX_IMAGE, started_at="t0", phase="prepare")
        assert ip.pinned_image == TARGET_IMAGE
        assert ip.pinned_nginx_image == TARGET_NGINX_IMAGE

    def test_an_explicit_revert_to_no_image_survives_the_toml_round_trip(self):
        """`BenchConfig.export_to_toml` dumps nested models via `model_dump(exclude_none=True)`
        (see `Deployments`' own docstring): an explicit `worker_image = None` is DROPPED from
        the TOML, and `import_from_toml` reconstructs `InProgressDeploy` from exactly the keys
        present -- a missing `worker_image` key falls back to the field default, which is also
        None, so the value survives regardless. `worker_pin_set = True` (not None) is never
        dropped, which is the only reason it exists: without it, a reload could not tell this
        apart from a park that never diverged, and `pinned_image` would wrongly read `app_image`."""
        ip = InProgressDeploy(app_image=TARGET_IMAGE, started_at="t0", phase="swap")
        ip.worker_image = None
        ip.worker_nginx_image = None
        ip.worker_pin_set = True

        dumped = ip.model_dump(exclude_none=True)
        assert "worker_image" not in dumped  # the drop this test exists to cross
        assert dumped["worker_pin_set"] is True

        reloaded = InProgressDeploy(**dumped)
        assert reloaded.pinned_image is None
        assert reloaded.pinned_nginx_image is None

    def test_an_explicit_divergence_wins_over_the_target(self):
        """An abort/rollback recorded a revert away from the target -- `_abort_rolling` reverting
        to the pre-switch image while the park itself survives a schema-moved failure."""
        ip = InProgressDeploy(app_image=TARGET_IMAGE, started_at="t0", phase="swap")
        ip.worker_image = CURRENT_IMAGE
        ip.worker_nginx_image = CURRENT_NGINX_IMAGE
        ip.worker_pin_set = True
        assert ip.pinned_image == CURRENT_IMAGE
        assert ip.pinned_nginx_image == CURRENT_NGINX_IMAGE

    def test_an_explicit_revert_to_nothing_is_not_mistaken_for_unset(self):
        """A revert with no prior deployment to fall back to records `worker_image = None`
        explicitly; `pinned_image` must read that as None, not silently fall back to the
        switch's own target."""
        ip = InProgressDeploy(app_image=TARGET_IMAGE, started_at="t0", phase="swap")
        ip.worker_image = None
        ip.worker_nginx_image = None
        ip.worker_pin_set = True
        assert ip.pinned_image is None
        assert ip.pinned_nginx_image is None


class TestRecordPin:
    def test_no_deployments_at_all_resolves_to_nothing(self):
        config = SimpleNamespace(deployments=None)
        assert record_pin(config) == (None, None)

    def test_no_park_resolves_to_current(self):
        deployments = Deployments(
            current=Deployment(app_image=CURRENT_IMAGE, nginx_image=CURRENT_NGINX_IMAGE, deployed_at="t0", migrate_status="migrated")
        )
        config = SimpleNamespace(deployments=deployments)
        assert record_pin(config) == (CURRENT_IMAGE, CURRENT_NGINX_IMAGE)

    def test_an_open_park_overrides_current(self):
        """The core invariant this ticket exists for: while a switch is open, the workers
        compose follows the park's own pin, not whatever `current` still says -- the SAME
        answer regardless of which of the two writers (`pin_workers_to_current_deployment`,
        `generate_compose`) asks."""
        deployments = Deployments(
            current=Deployment(app_image=CURRENT_IMAGE, nginx_image=CURRENT_NGINX_IMAGE, deployed_at="t0", migrate_status="migrated"),
            in_progress=InProgressDeploy(app_image=TARGET_IMAGE, nginx_image=TARGET_NGINX_IMAGE, started_at="t1", phase="migrate"),
        )
        config = SimpleNamespace(deployments=deployments)
        assert record_pin(config) == (TARGET_IMAGE, TARGET_NGINX_IMAGE)

    def test_an_open_park_reverted_to_old_overrides_current_too(self):
        ip = InProgressDeploy(app_image=TARGET_IMAGE, started_at="t1", phase="swap")
        ip.worker_image = CURRENT_IMAGE
        ip.worker_nginx_image = CURRENT_NGINX_IMAGE
        ip.worker_pin_set = True
        deployments = Deployments(
            current=Deployment(app_image=CURRENT_IMAGE, nginx_image=CURRENT_NGINX_IMAGE, deployed_at="t0", migrate_status="migrated"),
            in_progress=ip,
        )
        config = SimpleNamespace(deployments=deployments)
        assert record_pin(config) == (CURRENT_IMAGE, CURRENT_NGINX_IMAGE)
