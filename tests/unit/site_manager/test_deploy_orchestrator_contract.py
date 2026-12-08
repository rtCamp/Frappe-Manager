"""Characterization contract for the image deploy / switch / rollback pipeline.

``DeployOrchestrator`` is the highest-consequence module in the product: a bug
here leaves a customer's bench half-migrated, dark behind a maintenance page, or
running on the wrong image. These tests pin the DECISIONS and the PHASE
ORDER, not the plumbing:

* what ``__init__`` binds and what ``_require_image_mode`` re-binds / refuses,
* the maintenance-mode window -- when it opens, which phases it spans, and every
  path that closes it again,
* the ``migrate = true | false`` resolution and the runtime override that beats it,
* the backup decision (``backup_db`` true/false/``'auto'``) and the fact that a
  ``--restore-db`` dump counts as a schema step exactly like a migrate,
* where ``drain_workers`` sits and that a ``False`` return is an ABORT GATE --
  workers resumed, nothing backed up, migrated or swapped,
* the pre-swap abort handler (compose restored, maintenance dropped),
* the migrate-failure path (no swap, failure notifications, conditional
  ``rollback_db`` restore) and the health-gate rollback path,
* every hook invocation point and its host/container ordering + env.

They are characterization tests: they describe TODAY's behaviour so a later
refactor is provably behaviour-preserving. Where the current behaviour looks
surprising it is pinned as-is, not fixed.
"""

import json
import shlex
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from frappe_manager import CONTAINER_BENCH_DIR
from frappe_manager.docker import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.exceptions import NonInteractiveError
from frappe_manager.site_manager.bench_config import (
    BenchRuntime,
    DatabaseConfig,
    DatabaseEngine,
    Deployment,
    Deployments,
    FMBenchEnvType,
    InProgressDeploy,
    JobsConfig,
    RedisConfig,
    SiteCreationRecord,
    SiteMigration,
    SwitchConfig,
    SwitchHooks,
    SwitchHookScripts,
    WorkersConfig,
)
from frappe_manager.site_manager.modules import db_tls
from frappe_manager.site_manager.modules.compose_shape import REDIS_IDENTITY_MARKER
from frappe_manager.site_manager.modules.deploy_orchestrator import (
    BENCH_BIN,
    DEV_WEB_SUPERVISOR_GROUP,
    DEV_WEB_SUPERVISOR_PROGRAM,
    DRAIN_EXEC_TIMEOUT_MARGIN_SECONDS,
    EXEC_PROBE_TIMEOUT_SECONDS,
    NGINX_QUIT_GRACE,
    PROD_WEB_SUPERVISOR_PROGRAM,
    PROXY_DROP_DEADLINE,
    RELOAD_SUPERVISORD_READY_INTERVAL,
    RELOAD_SUPERVISORD_READY_RETRIES,
    RELOAD_SUPERVISORD_READY_RETRIES_IMAGE,
    SUPERVISORD_CONF,
    BackgroundTierSwapError,
    DeployError,
    DeployOrchestrator,
    DrainQueueUnreachable,
    DrainUnavailable,
    RestoreNotConfirmed,
)

SITE = "shop.localhost"
#: The bench's SECOND site. Named so it sorts BEFORE the primary, deliberately: the multi-site
#: tests pin `site_names` order (primary first), and a loop that sorted, set-ified or reversed
#: its sites would otherwise agree with the expected order by accident and pass anyway.
SITE2 = "annex.localhost"
NEW_TAG = "reg.example/shop:v2"
OLD_TAG = "reg.example/shop:v1"
#: What `_resolve_nginx_image`'s test double hands back for `NEW_TAG`/`OLD_TAG` when no
#: explicit companion is given -- stands in for the `fm.nginx.image` label lookup so these
#: tests never touch a real daemon. `TestResolveNginxImage` pins the resolver itself.
NEW_NGINX_TAG = "reg.example/shop-nginx:v2"
OLD_NGINX_TAG = "reg.example/shop-nginx:v1"
_NGINX_PAIRS = {NEW_TAG: NEW_NGINX_TAG, OLD_TAG: OLD_NGINX_TAG}


def _nginx_for(image, explicit=None):
    """Test double for `_resolve_nginx_image`: explicit wins, else the recorded pair."""
    return explicit or _NGINX_PAIRS.get(image, f"{image}-nginx")


def _current_state(image, deployed_at="t0", migrate_status="migrated"):
    """A minimal `Deployments` with only `current` set -- the common shape most of these
    tests need when they only care that the pipeline reads back a recorded current image."""
    return Deployments(current=Deployment(app_image=image, deployed_at=deployed_at, migrate_status=migrate_status))


# --------------------------------------------------------------------- fakes


class FakeConfig:
    """Duck-typed stand-in for BenchConfig: only what the orchestrator reads."""

    def __init__(
        self, root_path, switch=None, workers=None, deployments=None, site_names=None, redis=None, jobs=None
    ):
        self.runtime = BenchRuntime.image
        self.image = NEW_TAG
        # The bench name, which the halted-rollback message needs to hand back a runnable
        # recovery command rather than just a symptom.
        self.name = "mybench"
        self.switch = switch if switch is not None else SwitchConfig()
        self.workers = workers
        self.root_path = str(root_path)
        self.deployments = deployments
        # Every site the bench serves, primary first: the list every schema-grade step of the
        # pipeline walks. One entry unless a test asks for more, so the single-site cases below
        # keep pinning the single call they always pinned.
        self.site_names = list(site_names) if site_names else [SITE]
        self.db_name = "_shopdb"
        self.apps_list = []
        self.apps_from = None
        self.base_image = None
        self.registry = None
        self.database = {}
        # Engine override for a site on fm's OWN server (no external record): keyed by site,
        # absent means mariadb. Separate from `self.database` because an internal postgres
        # site must still answer None from `get_database_config` (fm's own server).
        self.internal_engines = {}
        # None (the default for every test that does not ask) is a bench with no external
        # `[redis]` -- fm's managed redis-cache/redis-queue containers, which can never
        # collide, so `_refuse_redis_identity_collision` no-ops without touching `_exec_frappe`
        # at all and every existing phase-order assertion below is unaffected by its presence.
        self.redis = redis
        # None (the default) is an un-paused bench: `fmx jobs pause` is the only writer, and its
        # `paused_at` is what `resume_workers` checks before lifting any suspend THIS pipeline made.
        self.jobs = jobs
        # Only `_reload_frappe_web`'s own tests below set this to `.dev`; every other pipeline
        # test never calls it (`set_maintenance_mode` is fully mocked in `SPIED`), so prod is a
        # safe, unexercised default here.
        self.environment_type = FMBenchEnvType.prod
        self.export_to_toml = MagicMock()

    def get_database_config(self, site):
        return self.database.get(site)

    def get_database(self, site=None):
        """The engine question `get_database_config` cannot answer for an fm-managed site:
        an external entry (set via ``self.database``) already carries it; an internal site
        defaults to mariadb unless ``self.internal_engines`` names otherwise."""
        entry = self.database.get(site)
        if entry is not None:
            return entry
        return SimpleNamespace(type=self.internal_engines.get(site, DatabaseEngine.mariadb))


def make_bench(tmp_path, config):
    bench_path = tmp_path / "bench"
    (bench_path / "workspace" / "frappe-bench" / "logs").mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        # bench, site and domain are one string today, and this stand-in must carry all three
        # because the orchestrator correctly asks for the site where it means the site.
        name=SITE,
        site_name=SITE,
        primary_domain=SITE,
        domains=[SITE],
        path=bench_path,
        bench_config=config,
        docker_client=MagicMock(),
        compose_file_manager=MagicMock(),
        docker_ops=MagicMock(),
        workers=MagicMock(),
        set_common_bench_config=MagicMock(),
        set_bench_site_config=MagicMock(),
        unmanaged_site_dirs=MagicMock(return_value=[]),
        restart_workers_containers_services=MagicMock(),
    )


def make_orch(tmp_path, switch=None, workers=None, deployments=None, site_names=None, redis=None, jobs=None):
    config = FakeConfig(
        tmp_path,
        switch=switch,
        workers=workers,
        deployments=deployments,
        site_names=site_names,
        redis=redis,
        jobs=jobs,
    )
    bench = make_bench(tmp_path, config)
    return DeployOrchestrator(bench, output_handler=MagicMock())


def docker_error(msg="boom", stdout=None, stderr=None, exit_code=1):
    return DockerException(
        ["docker", "compose", "run"], SubprocessOutput(stdout or [msg], stderr or [], [msg], exit_code)
    )


# ----------------------------------------------------- _check_sites_before_deploy: half-made site


def test_a_switch_is_refused_while_a_site_creation_is_unfinished(tmp_path):
    """B24: a kill or a caught failure during `fmx create` can leave `new-site` run but the
    bench's own record of it unfinished (`[site_creation]`). Switching such a bench would migrate
    a site fmx itself does not yet consider done, so it is refused outright, before anything is
    fetched or stopped, naming the same repair a second `fmx create` is refused for."""
    orch = make_orch(tmp_path)
    orch.config.site_creation = SiteCreationRecord(site=SITE, started_at="2026-01-01T00:00:00+00:00")

    with pytest.raises(DeployError) as excinfo:
        orch._check_sites_before_deploy()

    message = str(excinfo.value)
    assert "was interrupted, so the site is half made" in message
    assert f"fmx delete {orch.bench.name}/{SITE}" in message


def test_a_switch_proceeds_once_the_site_creation_marker_is_absent(tmp_path):
    """The common case -- no unfinished create -- must not be caught by the new guard."""
    orch = make_orch(tmp_path)
    orch.config.site_creation = None

    orch._check_sites_before_deploy()


# --------------------------------------------------------------- deploy rig


#: Everything ``deploy()`` delegates to. Replaced by spies attached to one
#: parent mock so ``manager.mock_calls`` is a single ordered transcript.
SPIED = (
    "_resolve_nginx_image",
    "_fetch_image",
    "_snapshot_compose",
    "_restore_compose",
    "_pin_workers",
    "set_maintenance_mode",
    "drain_workers",
    "suspend_workers_now",
    "resume_workers",
    "_backup_all",
    "_restore_db",
    "_migrate",
    "_notify_after_migrate",
    "_run_host_hook",
    "_run_container_hook",
    "_rolling_swap",
    "_up_workers",
    "_health_check",
    "_ensure_nginx",
    "_refresh_apps_txt",
    "_install_new_apps",
    "_apply_config_merges",
    "_exec_frappe",
    "_record",
    "rollback",
    "prune_releases",
)

DEFAULT_RESULTS = {
    "_snapshot_compose": {"return_value": {"snap": b"x"}},
    "drain_workers": {"return_value": True},
    "_health_check": {"return_value": True},
    # (started, error): matches `_ensure_nginx`'s real return shape, so a test that never
    # overrides it still gets a plain success instead of an unconfigured MagicMock to unpack.
    "_ensure_nginx": {"return_value": (True, None)},
    # list[str] of pinned worker service names; empty keeps the phase-order transcript free of
    # the `__bool__`/`__iter__` magic-method calls an unconfigured MagicMock would log.
    "_pin_workers": {"return_value": []},
    # Test double for the label lookup: explicit wins, else the recorded pair (`_nginx_for`).
    # Not manager-attached (see the `rig` fixture) -- resolving a companion is not a pipeline
    # PHASE the phase-order tests pin, so it never appears in `r.order`.
    "_resolve_nginx_image": {"side_effect": _nginx_for},
}


class Rig:
    """A DeployOrchestrator whose collaborators are ordered spies."""

    def __init__(self, orch, manager, backups):
        self.orch = orch
        self.manager = manager
        #: What the spied ``_backup_all`` returns: one dump per site, keyed by site.
        self.backups = backups

    @property
    def order(self):
        """Phase transcript, minus the ``_frappe_running`` gate probes."""
        return [name for name, _a, _k in self.manager.mock_calls if name != "_frappe_running"]

    def calls(self, name):
        return [(a, k) for n, a, k in self.manager.mock_calls if n == name]

    def hook_phases(self):
        return [
            (name, a[1], a[0])
            for name, a, _k in self.manager.mock_calls
            if name in ("_run_host_hook", "_run_container_hook")
        ]


@pytest.fixture
def rig(tmp_path):
    """Factory: ``rig(switch=..., running=True, ...)`` -> :class:`Rig`."""

    def _make(switch=None, workers=None, deployments=None, running=True, site_names=None, redis=None, **overrides):
        orch = make_orch(
            tmp_path,
            switch=switch,
            workers=workers,
            deployments=deployments,
            site_names=site_names,
            redis=redis,
        )
        manager = MagicMock()
        backups = {site: tmp_path / "backups" / f"db-{site}.sql" for site in orch.sites}

        results = dict(DEFAULT_RESULTS)
        results["_backup_all"] = {"return_value": backups}
        for key, value in overrides.items():
            results[key] = value if isinstance(value, dict) else {"return_value": value}

        for name in SPIED:
            spy = MagicMock(**results.get(name, {}))
            if name != "_resolve_nginx_image":
                manager.attach_mock(spy, name)
            setattr(orch, name, spy)

        running_spy = MagicMock(return_value=running)
        manager.attach_mock(running_spy, "_frappe_running")
        orch._frappe_running = running_spy

        for owner, attr, label in (
            (orch.docker, "run", "preflight_run"),
            (orch.docker.compose, "up", "compose_up"),
            (orch.docker_ops, "render_image_compose", "render_image_compose"),
            (orch.bench, "restart_workers_containers_services", "restart_workers_containers_services"),
        ):
            spy = MagicMock(**results.get(label, {}))
            manager.attach_mock(spy, label)
            setattr(owner, attr, spy)

        return Rig(orch, manager, backups)

    return _make


# ============================================================== construction


class TestBinding:
    """``switch_config`` / ``workers_config`` bind at ``__init__``."""

    def test_init_binds_switch_and_workers_from_config(self, tmp_path):
        switch = SwitchConfig(migrate=False, keep_releases=3)
        workers = WorkersConfig(drain=False, drain_timeout=42)
        orch = make_orch(tmp_path, switch=switch, workers=workers)
        assert orch.switch_config is switch
        assert orch.workers_config is workers

    def test_init_substitutes_default_workers_config_when_absent(self, tmp_path):
        orch = make_orch(tmp_path, workers=None)
        assert isinstance(orch.workers_config, WorkersConfig)
        assert orch.workers_config.drain is True
        assert orch.workers_config.drain_timeout == 300

    def test_init_leaves_migrate_state_unset(self, tmp_path):
        orch = make_orch(tmp_path)
        assert orch._migrate_status is None
        assert orch._migrate_log_host is None
        assert orch._migrate_log_container is None

    def test_require_image_mode_refuses_mount_runtime(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.config.runtime = BenchRuntime.mount
        with pytest.raises(DeployError, match="not in image runtime"):
            orch._require_image_mode()

    def test_require_image_mode_refuses_missing_image(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.config.image = None
        with pytest.raises(DeployError, match="No image configured"):
            orch._require_image_mode()

    def test_require_image_mode_rebinds_configs_replaced_after_init(self, tmp_path):
        """A config reloaded between construction and deploy must win."""
        orch = make_orch(tmp_path)
        fresh_switch = SwitchConfig(migrate=False)
        fresh_workers = WorkersConfig(drain=False)
        orch.config.switch = fresh_switch
        orch.config.workers = fresh_workers
        orch._require_image_mode()
        assert orch.switch_config is fresh_switch
        assert orch.workers_config is fresh_workers

    def test_require_image_mode_defaults_configs_that_are_none(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.config.switch = None
        orch.config.workers = None
        orch._require_image_mode()
        assert orch.switch_config == SwitchConfig()
        assert orch.workers_config == WorkersConfig()


class TestStartupBudget:
    """The gate that decides whether a deploy took was a frozen 90s (retries=45, interval=2) with
    no knob, so on a host where a dev bench boots in ~3 minutes every switch failed deterministically
    -- and then its rollback failed the same gate, halting the bench in maintenance."""

    def test_the_configured_budget_decides_how_long_the_gate_waits(self, tmp_path):
        orch = make_orch(tmp_path, switch=SwitchConfig(startup_timeout=600))
        assert orch._startup_retries(interval=2) == 300

    def test_a_budget_shorter_than_one_poll_still_polls_once(self, tmp_path):
        orch = make_orch(tmp_path, switch=SwitchConfig(startup_timeout=0))
        assert orch._startup_retries(interval=2) == 1


class TestSwitchHookLookup:
    def test_no_hooks_configured_yields_none(self, tmp_path):
        orch = make_orch(tmp_path, switch=SwitchConfig(hooks=None))
        assert orch._switch_hook("before_restart") is None
        assert orch._switch_hook("before_restart", host=True) is None

    def test_container_and_host_hooks_are_separate_slots(self, tmp_path):
        hooks = SwitchHooks(
            before_restart="echo container",
            host=SwitchHookScripts(before_restart="echo host"),
        )
        orch = make_orch(tmp_path, switch=SwitchConfig(hooks=hooks))
        assert orch._switch_hook("before_restart") == "echo container"
        assert orch._switch_hook("before_restart", host=True) == "echo host"

    def test_host_slot_absent_yields_none_not_the_container_value(self, tmp_path):
        hooks = SwitchHooks(before_restart="echo container", host=None)
        orch = make_orch(tmp_path, switch=SwitchConfig(hooks=hooks))
        assert orch._switch_hook("before_restart", host=True) is None


# ================================================================ the drain


class TestDrainWorkers:
    """The drain is an abort gate: True == safe to proceed."""

    def _drainable(self, tmp_path, **kw):
        orch = make_orch(tmp_path, workers=WorkersConfig(**kw))
        orch._frappe_running = MagicMock(return_value=True)
        orch._exec_frappe = MagicMock()
        return orch

    def test_drain_disabled_is_safe_without_touching_the_container(self, tmp_path):
        orch = self._drainable(tmp_path, drain=False)
        assert orch.drain_workers() is True
        orch._exec_frappe.assert_not_called()

    def test_frappe_not_running_is_safe_without_touching_the_container(self, tmp_path):
        orch = self._drainable(tmp_path)
        orch._frappe_running = MagicMock(return_value=False)
        assert orch.drain_workers() is True
        orch._exec_frappe.assert_not_called()

    def test_drain_suspends_then_waits_with_the_configured_budget(self, tmp_path):
        orch = self._drainable(
            tmp_path,
            drain_timeout=120,
            drain_poll=7,
            skip_stale=False,
            stale_timeout=9,
        )
        assert orch.drain_workers() is True
        (command,), _ = orch._exec_frappe.call_args
        assert "control_rq_workers(ActionEnum.suspend)" in command
        assert "wait_for_rq_workers_suspended(120, 7, skip_stale=False, stale_timeout=9)" in command
        # exit 3 is the timeout signal the wrapper turns into a False return.
        assert "else 3" in command

    @pytest.mark.parametrize("drain_timeout", [120, 900])
    def test_the_outer_exec_timeout_exceeds_and_tracks_the_configured_drain_timeout(self, tmp_path, drain_timeout):
        """The outer docker-exec bound must outlive the inner `wait_for_rq_workers_suspended`
        wait, or a healthy slow drain gets killed by the wrapper meant to be its safety net --
        and it must move WITH `drain_timeout` rather than being a fixed number beside it."""
        orch = self._drainable(tmp_path, drain_timeout=drain_timeout)
        assert orch.drain_workers() is True
        _, kwargs = orch._exec_frappe.call_args
        assert kwargs["exec_timeout"] == drain_timeout + DRAIN_EXEC_TIMEOUT_MARGIN_SECONDS
        assert kwargs["exec_timeout"] > drain_timeout

    def test_the_wait_giving_up_with_exit_3_is_the_timeout_and_returns_false(self, tmp_path):
        orch = self._drainable(tmp_path)
        orch._exec_frappe = MagicMock(side_effect=docker_error("exit 3", exit_code=3))
        assert orch.drain_workers() is False

    def test_an_exec_that_never_ran_is_not_reported_as_a_timeout(self, tmp_path):
        """Was `return False` for ANY exception, which `fm restart` renders as "drain
        timed out after 300s" -- on an image predating fmx the exec fails in
        milliseconds and no drain_timeout can ever make it succeed."""
        orch = self._drainable(tmp_path)
        orch._exec_frappe = MagicMock(
            side_effect=docker_error(
                'OCI runtime exec failed: exec: "/opt/uv-tools/fmx/bin/python": stat: no such file or directory',
                exit_code=127,
            )
        )
        with pytest.raises(DrainUnavailable) as exc:
            orch.drain_workers()
        assert "fmx" in str(exc.value)
        assert "image" in str(exc.value)
        assert "no such file or directory" in str(exc.value)
        assert "timed out" not in str(exc.value)

    def test_a_queue_that_does_not_answer_is_its_own_failure(self, tmp_path):
        """fmx ran; the redis behind it did not answer. Reporting that as a timeout sends the
        operator to raise `drain_timeout`, which cannot reach an endpoint that is down, and the
        message never mentions redis at all. The endpoint is named, whether it is fm's own
        container or an external \\[redis].queue."""
        orch = self._drainable(tmp_path)
        orch._exec_frappe = MagicMock(
            side_effect=docker_error(
                "Error: Failed to connect to Redis: Error 111 connecting to r.example:6379.",
                exit_code=3,
            )
        )

        with pytest.raises(DrainQueueUnreachable) as exc:
            orch.drain_workers()

        assert "--no-drain" in str(exc.value)
        assert "timed out" not in str(exc.value)
        assert "fmx self update-images" not in str(exc.value), "not the missing-fmx remedy"

    def test_a_caller_can_name_its_own_escape_text(self, tmp_path):
        """A caller can pass its own escape wording instead of the `--no-drain` default --
        `fmx switch` names both its own `--no-drain` flag and the permanent `[workers].drain =
        false` escape."""
        orch = self._drainable(tmp_path)
        orch._exec_frappe = MagicMock(
            side_effect=docker_error(
                "Error: Failed to connect to Redis: Error 111 connecting to r.example:6379.",
                exit_code=3,
            )
        )

        with pytest.raises(DrainQueueUnreachable) as exc:
            orch.drain_workers(
                escape="re-run with --no-drain, or set \\[workers].drain = false, to proceed and "
                "interrupt whatever the workers are doing."
            )

        assert "--no-drain" in str(exc.value)
        assert "\\[workers].drain = false" in str(exc.value)

    def _worker_containers(self, orch, running: list[str]) -> None:
        """Wires `orch.bench.workers` so `_running_worker_container_count` sees `running`
        containers as `docker compose ps` would report them -- the same
        container-names-then-statuses shape `bench_info.py`'s services card reads."""
        names = {name: name for name in running}
        orch.bench.workers.compose_file_manager.get_container_names.return_value = names
        orch.bench.workers.docker_client.compose.get_all_services_status.return_value = [
            {"Name": name, "State": "running"} for name in running
        ]

    def test_drain_message_names_no_still_starting_note_when_fully_registered(self, tmp_path):
        orch = self._drainable(tmp_path)
        orch._exec_frappe = MagicMock(return_value=SimpleNamespace(stdout=["2"]))
        self._worker_containers(orch, ["w1", "w2"])
        assert orch.drain_workers() is True
        orch.output.print.assert_called_once_with("Drained 2 RQ worker(s)")

    def test_drain_message_names_still_starting_containers_plural(self, tmp_path):
        """A container can be `Up` with its `rq worker` process still importing frappe and
        connecting to redis before `get_rq_worker_status()` ever sees it -- draining 0 jobs
        moments after `fmx start` must not read like an empty queue."""
        orch = self._drainable(tmp_path)
        orch._exec_frappe = MagicMock(return_value=SimpleNamespace(stdout=["0"]))
        self._worker_containers(orch, ["w1", "w2"])
        assert orch.drain_workers() is True
        orch.output.print.assert_called_once_with(
            "Drained 0 RQ worker(s) (2 worker containers still starting, not yet registered)"
        )

    def test_drain_message_still_starting_note_uses_singular_grammar_for_one(self, tmp_path):
        orch = self._drainable(tmp_path)
        orch._exec_frappe = MagicMock(return_value=SimpleNamespace(stdout=["1"]))
        self._worker_containers(orch, ["w1", "w2"])
        assert orch.drain_workers() is True
        orch.output.print.assert_called_once_with(
            "Drained 1 RQ worker(s) (1 worker container still starting, not yet registered)"
        )

    def test_resume_is_a_noop_when_drain_is_disabled(self, tmp_path):
        orch = self._drainable(tmp_path, drain=False)
        orch.resume_workers()
        orch._exec_frappe.assert_not_called()

    def test_resume_issues_the_resume_action(self, tmp_path):
        orch = self._drainable(tmp_path)
        orch.resume_workers()
        (command,), _ = orch._exec_frappe.call_args
        assert "control_rq_workers(ActionEnum.resume)" in command

    def test_resume_failure_warns_but_never_raises(self, tmp_path):
        orch = self._drainable(tmp_path)
        orch._exec_frappe = MagicMock(side_effect=docker_error("no container"))
        orch.resume_workers()  # must not raise
        assert orch.output.warning.called

    def test_resume_is_a_noop_when_an_operator_pause_is_recorded(self, tmp_path):
        """`fmx jobs pause`'s hold is independent of whatever this switch suspended RQ for;
        lifting it here would silently undo an operator's explicit pause with no trace."""
        orch = make_orch(tmp_path, jobs=JobsConfig(paused_at="2024-01-01T00:00:00+00:00"))
        orch._frappe_running = MagicMock(return_value=True)
        orch._exec_frappe = MagicMock()
        orch.resume_workers()
        orch._exec_frappe.assert_not_called()


# ========================================================= deploy: ordering


class TestDeployPhaseOrder:
    def test_default_migrate_deploy_runs_the_documented_phase_order(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG)
        assert r.order == [
            "_fetch_image",
            "preflight_run",
            "_snapshot_compose",
            "render_image_compose",
            "_pin_workers",
            "set_maintenance_mode",  # ON
            "drain_workers",
            "_backup_all",
            "_refresh_apps_txt",  # before migrate -- migrate reads the host apps.txt too
            "_run_host_hook",  # host_before_migrate
            "_run_container_hook",  # before_migrate
            "_migrate",
            "_run_container_hook",  # after_migrate
            "_run_host_hook",  # host_after_migrate
            "_run_host_hook",  # host_before_restart
            "_run_container_hook",  # before_restart
            "_rolling_swap",
            "_health_check",
            "_refresh_apps_txt",  # before install_new_apps
            "_install_new_apps",
            "_apply_config_merges",
            "_exec_frappe",  # clear-cache
            "resume_workers",  # after finalize succeeds -- Parking must not resume into a half-finished one
            "_run_container_hook",  # after_restart
            "_run_host_hook",  # host_after_restart
            "set_maintenance_mode",  # OFF
            "_record",
        ]

    def test_preflight_boot_check_precedes_every_change(self, rig):
        r = rig(preflight_run={"side_effect": docker_error("no such image")})
        with pytest.raises(DeployError, match="Pre-flight boot check failed"):
            r.orch.deploy(NEW_TAG)
        assert r.order == ["_fetch_image", "preflight_run"]
        # Nothing was snapshotted, so nothing had to be restored.
        r.orch._restore_compose.assert_not_called()

    def test_fetch_failure_aborts_before_the_preflight(self, rig):
        r = rig(_fetch_image={"side_effect": DeployError("pull refused")})
        with pytest.raises(DeployError, match="pull refused"):
            r.orch.deploy(NEW_TAG)
        assert r.order == ["_fetch_image"]

    def test_compose_is_repinned_to_the_new_image_before_the_migrate_decision(self, rig):
        r = rig(switch=SwitchConfig(migrate=True))
        r.orch.deploy(NEW_TAG)
        r.orch.docker_ops.render_image_compose.assert_called_once_with(NEW_TAG, NEW_NGINX_TAG)
        r.orch._pin_workers.assert_any_call(NEW_TAG, NEW_NGINX_TAG)
        assert r.order.index("render_image_compose") < r.order.index("_migrate")

    def test_backup_is_taken_at_the_quiesced_point(self, rig):
        """Maintenance on, workers drained, and only THEN the dump."""
        r = rig()
        r.orch.deploy(NEW_TAG)
        order = r.order
        assert order.index("set_maintenance_mode") < order.index("drain_workers") < order.index("_backup_all")
        assert order.index("_backup_all") < order.index("_migrate")

    def test_backup_directory_is_a_timestamped_deploy_dir_under_backups(self, rig, tmp_path):
        r = rig()
        r.orch.deploy(NEW_TAG)
        (backup_dir,), _ = r.orch._backup_all.call_args
        assert backup_dir.parent == tmp_path / "bench" / "backups"
        assert backup_dir.name.startswith("deploy-")

REDIS_CACHE_URL = "redis://cache-box:6379/0"
REDIS_QUEUE_URL = "redis://10.2.0.19:6379/0"  # measured live: this IP IS cache-box


def _redis_reply(run_ids):
    text = f"{REDIS_IDENTITY_MARKER} " + json.dumps({"run_ids": run_ids})
    return SubprocessOutput(stdout=[text], stderr=[], combined=[text], exit_code=0)


class TestRedisIdentityPreflight:
    """``_refuse_redis_identity_collision``: the container-side second gate for the
    hostname-vs-its-own-IP collision the host-side string check cannot see. Runs as the
    very first thing ``deploy()`` does. The identity LOGIC itself (SAME/DIFFERENT/UNKNOWN)
    is pinned against a fake ``Runner`` in ``test_compose_shape.py``; these tests are the
    WIRING -- placement, refusal shape, and that UNKNOWN never blocks.
    """

    def test_no_external_redis_never_execs_before_the_fetch(self, rig):
        """No ``[redis]``: fm's own managed containers can never collide, so the check is a
        silent no-op and the documented phase order (pinned above) is unaffected by its
        presence."""
        r = rig()
        r.orch.deploy(NEW_TAG)
        assert r.order[0] == "_fetch_image"

    def test_a_same_verdict_refuses_before_any_mutation(self, rig):
        redis = RedisConfig(cache=REDIS_CACHE_URL, queue=REDIS_QUEUE_URL)
        r = rig(redis=redis, _exec_frappe={"return_value": _redis_reply(["run-id-abc", "run-id-abc"])})

        with pytest.raises(DeployError, match="same live server"):
            r.orch.deploy(NEW_TAG)

        # Nothing else ran: no fetch, no compose snapshot, no backup, no maintenance, no migrate.
        assert r.order == ["_exec_frappe"]

    def test_a_different_verdict_proceeds_through_the_fetch(self, rig):
        redis = RedisConfig(cache=REDIS_CACHE_URL, queue=REDIS_QUEUE_URL)
        r = rig(redis=redis, _exec_frappe={"return_value": _redis_reply(["run-id-abc", "run-id-xyz"])})

        r.orch.deploy(NEW_TAG)  # must not raise

        assert r.order[0] == "_exec_frappe"
        assert r.order[1] == "_fetch_image"

    def test_an_unknown_verdict_never_refuses_and_logs_at_debug(self, rig):
        """A managed provider or a proxy restricting ``INFO``: nothing actionable, so this is
        a DEBUG log through the module logger, never ``output.warning`` (never stdout)."""
        redis = RedisConfig(cache=REDIS_CACHE_URL, queue=REDIS_QUEUE_URL)
        r = rig(redis=redis, _exec_frappe={"return_value": _redis_reply([None, "run-id-xyz"])})
        r.orch.logger = MagicMock()

        r.orch.deploy(NEW_TAG)  # must not raise

        assert r.orch.logger.debug.called
        assert r.order[0] == "_exec_frappe"
        assert r.order[1] == "_fetch_image"
        r.orch.output.warning.assert_not_called()

    def test_a_nonzero_exec_exit_is_unknown_and_still_proceeds(self, rig):
        """The exec itself failing (not just the redis connection inside it) is exactly as
        unanswerable as a garbled reply, and must not refuse the deploy either."""
        redis = RedisConfig(cache=REDIS_CACHE_URL, queue=REDIS_QUEUE_URL)
        r = rig(
            redis=redis,
            _exec_frappe={
                "side_effect": DockerException(
                    ["docker", "compose", "exec"],
                    SubprocessOutput(stdout=[], stderr=["boom"], combined=["boom"], exit_code=1),
                )
            },
        )
        r.orch.logger = MagicMock()

        r.orch.deploy(NEW_TAG)  # must not raise

        assert r.orch.logger.debug.called
        assert r.order[0] == "_exec_frappe"
        assert r.order[1] == "_fetch_image"



# =============================================== deploy: sites fm does not own


class TestUnmanagedSites:
    """`[sites]` reconciled against the disk before the deploy starts, in both directions.

    On disk but unrecorded: warned and left alone, the same rule ``fm delete`` follows, because a
    migration fm broke on a schema it disclaimed ownership of would be damage to the exact thing it
    promised not to touch. The warning is louder here than at delete, though: an unmigrated site
    keeps serving, now against new code, so it is the operator's to migrate by hand.

    Recorded but absent: refused, because that deploy cannot succeed and reaching the step that
    discovers it means maintenance mode is already up and the workers are already drained.
    """

    def test_every_unmanaged_dir_is_warned_about_once(self, rig):
        r = rig()
        r.orch.bench.unmanaged_site_dirs = MagicMock(return_value=["legacy.localhost", "old.localhost"])
        r.orch.deploy(NEW_TAG)
        warned = [str(c.args) for c in r.orch.output.warning.call_args_list if "NOT migrate" in str(c.args)]
        assert len(warned) == 2
        assert "sites/legacy.localhost/" in warned[0]
        assert "sites/old.localhost/" in warned[1]
        assert "bench --site old.localhost migrate" in warned[1]

    def test_an_unmanaged_dir_is_left_out_of_the_walk_and_stops_nothing(self, rig):
        """``self.sites`` is the recorded list, and it is the list every schema-grade step walks,
        so the unmanaged directory is untouched rather than refused."""
        r = rig()
        r.orch.bench.unmanaged_site_dirs = MagicMock(return_value=["legacy.localhost"])
        r.orch.deploy(NEW_TAG)
        assert r.orch.sites == [SITE]
        r.orch._record.assert_called_once()

    def test_the_warning_lands_before_the_image_is_even_fetched(self, rig):
        """Before it starts, not after it finished: the operator has to be able to stop it."""
        r = rig(_fetch_image={"side_effect": DeployError("pull refused")})
        r.orch.bench.unmanaged_site_dirs = MagicMock(return_value=["legacy.localhost"])
        with pytest.raises(DeployError, match="pull refused"):
            r.orch.deploy(NEW_TAG)
        assert any("NOT migrate" in str(c.args) for c in r.orch.output.warning.call_args_list)

    def test_a_bench_with_no_unmanaged_dirs_says_nothing(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG)
        assert not any("NOT migrate" in str(c.args) for c in r.orch.output.warning.call_args_list)

    def test_a_recorded_site_with_no_directory_refuses_and_names_the_repair(self, rig, tmp_path):
        """The mirror direction, and a refusal rather than a warning: every per-site step addresses
        a site by name and cannot skip one, so the deploy fails either way -- the only question is
        whether maintenance mode went up first. `fm delete BENCH/SITE` is the repair that works,
        since `remove_site` treats an absent site as the record being all that is left."""
        r = rig(site_names=[SITE, "ghost.localhost"])
        sites_dir = tmp_path / "bench" / "workspace" / "frappe-bench" / "sites" / SITE
        sites_dir.mkdir(parents=True, exist_ok=True)
        (sites_dir / "site_config.json").write_text("{}")

        with pytest.raises(DeployError) as excinfo:
            r.orch.deploy(NEW_TAG)

        message = str(excinfo.value)
        assert "ghost.localhost" in message
        assert f"fmx delete {SITE}/ghost.localhost" in message
        r.orch._fetch_image.assert_not_called()

    def test_a_sites_directory_that_cannot_be_read_refuses_nothing(self, rig):
        """Empty means "cannot tell", never "nothing exists" -- the rule `resolve_primary_site`
        follows. A bench mid-create records its sites before any directory is made."""
        r = rig()
        r.orch.deploy(NEW_TAG)
        r.orch._record.assert_called_once()


# =================================================== deploy: migrate decision


class TestMigrateDecision:
    def test_migrate_true_migrates(self, rig):
        r = rig(switch=SwitchConfig(migrate=True))
        r.orch.deploy(NEW_TAG)
        r.orch._migrate.assert_called_once_with(NEW_TAG)

    def test_migrate_false_skips_migrate_and_records_skipped(self, rig):
        r = rig(switch=SwitchConfig(migrate=False))
        r.orch.deploy(NEW_TAG)
        r.orch._migrate.assert_not_called()
        assert r.orch._record.call_args.args[1] == "skipped"

    def test_runtime_override_false_beats_config_true(self, rig):
        """Rollbacks pass migrate_override=False: old code must never migrate."""
        r = rig(switch=SwitchConfig(migrate=True))
        r.orch.deploy(NEW_TAG, migrate_override=False)
        r.orch._migrate.assert_not_called()

    def test_runtime_override_true_beats_config_false(self, rig):
        r = rig(switch=SwitchConfig(migrate=False))
        r.orch.deploy(NEW_TAG, migrate_override=True)
        r.orch._migrate.assert_called_once_with(NEW_TAG)


# ==================================================== deploy: maintenance mode


class TestMaintenanceWindow:
    def test_window_opens_before_the_drain_and_closes_after_the_post_hooks(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG)
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]
        order = r.order
        on, off = (i for i, n in enumerate(order) if n == "set_maintenance_mode")
        assert on < order.index("drain_workers")
        assert on < order.index("_migrate")
        assert order.index("_rolling_swap") < off
        assert order.index("_health_check") < off
        assert max(i for i, n in enumerate(order) if n == "_run_host_hook") < off
        assert off < order.index("_record")

    def test_no_schema_step_means_no_maintenance_page_at_all(self, rig):
        r = rig(switch=SwitchConfig(migrate=False))
        r.orch.deploy(NEW_TAG)
        r.orch.set_maintenance_mode.assert_not_called()

    def test_retired_maintenance_mode_key_has_no_effect_on_the_pipeline(self, rig):
        """`maintenance_mode`/`maintenance_mode_phases` never shipped and are gone from the
        model: a stray value under either name is a plain unrecognised extra, so it changes
        nothing here -- `maintenance` still defaults to `drain` and the page still goes up."""
        r = rig(switch=SwitchConfig(migrate=True, maintenance_mode=False, maintenance_mode_phases=[]))
        r.orch.deploy(NEW_TAG)
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]
        r.orch._migrate.assert_called_once()

    def test_a_migrating_switch_on_a_stopped_bench_refuses_before_touching_anything(self, rig):
        """The migrate one-shot cannot reach the bench's own redis while it is stopped, so the
        switch refuses up front, naming `fmx start`, and renders nothing."""
        r = rig(running=False)
        with pytest.raises(DeployError, match=r"is stopped, and this switch migrates. Start it first \('fmx start"):
            r.orch.deploy(NEW_TAG)
        r.orch.docker_ops.render_image_compose.assert_not_called()
        r.orch._migrate.assert_not_called()

    def test_a_restore_dump_opens_the_window_even_without_a_migrate(self, rig, tmp_path):
        dump = tmp_path / "old.sql"
        r = rig(switch=SwitchConfig(migrate=False))
        r.orch.deploy(NEW_TAG, restore_db_dumps={SITE: dump})
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]
        r.orch._restore_db.assert_called_once_with(SITE, dump, requested=True, confirmed=False)


class TestMaintenanceThreeValues:
    """`[switch].maintenance`: 'drain' (page before the drain gate, today's order), 'migrate'
    (page after the drain gate instead, while the site still served the drain), 'never' (no
    page at all). Placement is the only thing that changes; the window's other guarantees
    (TestMaintenanceWindow above) hold for every value that raises one at all."""

    def test_drain_mode_raises_the_page_before_the_drain_gate(self, rig):
        r = rig(switch=SwitchConfig(migrate=True, maintenance="drain"))
        r.orch.deploy(NEW_TAG)
        on = r.order.index("set_maintenance_mode")
        assert on < r.order.index("drain_workers")

    def test_migrate_mode_raises_the_page_after_the_drain_gate_not_before(self, rig):
        r = rig(switch=SwitchConfig(migrate=True, maintenance="migrate"))
        r.orch.deploy(NEW_TAG)
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]
        order = r.order
        on = order.index("set_maintenance_mode")
        assert order.index("drain_workers") < on < order.index("_backup_all")

    def test_never_mode_raises_no_page_even_while_migrating(self, rig):
        r = rig(switch=SwitchConfig(migrate=True, maintenance="never"))
        r.orch.deploy(NEW_TAG)
        r.orch.set_maintenance_mode.assert_not_called()
        r.orch._migrate.assert_called_once_with(NEW_TAG)
        r.orch._rolling_swap.assert_called_once()

    def test_no_drain_in_migrate_mode_suspends_and_interrupts_before_the_page(self, rig):
        """Approved order for migrate + --no-drain: suspend + interrupt first (site still
        serving), THEN the page goes up -- not the other way around."""
        r = rig(switch=SwitchConfig(migrate=True, maintenance="migrate"))
        r.orch.deploy(NEW_TAG, drain=False)
        order = r.order
        on = order.index("set_maintenance_mode")
        assert order.index("suspend_workers_now") < on
        assert order.index("restart_workers_containers_services") < on

    def test_per_run_flag_overrides_the_config_value(self, rig):
        r = rig(switch=SwitchConfig(migrate=True, maintenance="migrate"))
        r.orch.deploy(NEW_TAG, maintenance_override="never")
        r.orch.set_maintenance_mode.assert_not_called()


class TestMaintenanceWindowReport:
    """The one line "The maintenance window gets one name and three settings" promises before
    the pipeline's own steps: silent for the default, otherwise names the value and its
    source, with 'never' also naming what fmx cannot verify."""

    def _lines(self, r):
        return [c.args[0] for c in r.orch.output.print.call_args_list if c.args]

    def test_default_drain_with_no_flag_prints_nothing(self, rig):
        r = rig(switch=SwitchConfig(migrate=True))
        r.orch.deploy(NEW_TAG)
        assert not any("Maintenance window" in line for line in self._lines(r))

    def test_config_migrate_names_the_config_key_as_the_source(self, rig):
        r = rig(switch=SwitchConfig(migrate=True, maintenance="migrate"))
        r.orch.deploy(NEW_TAG)
        lines = [line for line in self._lines(r) if "Maintenance window" in line]
        assert lines == ["  Maintenance window: migrate (from \\[switch].maintenance)"]

    def test_flag_override_names_this_run_only_and_never_names_what_fmx_cannot_check(self, rig):
        r = rig(switch=SwitchConfig(migrate=True, maintenance="drain"))
        r.orch.deploy(NEW_TAG, maintenance_override="never")
        lines = [line for line in self._lines(r) if "Maintenance window" in line]
        assert lines == [
            "  Maintenance window: never (this run only); fmx cannot check that this "
            "migration only adds things"
        ]

    def test_no_schema_step_prints_nothing_regardless_of_mode(self, rig):
        r = rig(switch=SwitchConfig(migrate=False, maintenance="migrate"))
        r.orch.deploy(NEW_TAG)
        assert not any("Maintenance window" in line for line in self._lines(r))


# ======================================================== deploy: backup rule


class TestBackupDecision:
    def test_backup_db_true_dumps_even_without_a_schema_step(self, rig):
        r = rig(switch=SwitchConfig(migrate=False, backup_db=True))
        r.orch.deploy(NEW_TAG)
        r.orch._backup_all.assert_called_once()

    def test_backup_db_false_never_dumps(self, rig):
        r = rig(switch=SwitchConfig(migrate=True, backup_db=False))
        r.orch.deploy(NEW_TAG)
        r.orch._backup_all.assert_not_called()
        assert r.orch._record.call_args.kwargs["backups"] == {}

    def test_backup_db_auto_dumps_for_a_migrate(self, rig):
        r = rig(switch=SwitchConfig(migrate=True, backup_db="auto"))
        r.orch.deploy(NEW_TAG)
        r.orch._backup_all.assert_called_once()

    def test_backup_db_auto_skips_a_code_only_deploy_and_says_so(self, rig):
        r = rig(switch=SwitchConfig(migrate=False, backup_db="auto"))
        r.orch.deploy(NEW_TAG)
        r.orch._backup_all.assert_not_called()
        printed = " ".join(str(c.args) for c in r.orch.output.effect.call_args_list)
        assert "backup_db=auto: no schema change" in printed

    def test_backup_db_auto_dumps_for_a_restore_only_deploy(self, rig, tmp_path):
        r = rig(switch=SwitchConfig(migrate=False, backup_db="auto"))
        r.orch.deploy(NEW_TAG, restore_db_dumps={SITE: tmp_path / "old.sql"})
        r.orch._backup_all.assert_called_once()

    def test_backup_db_false_is_silent_not_the_auto_message(self, rig):
        r = rig(switch=SwitchConfig(migrate=False, backup_db=False))
        r.orch.deploy(NEW_TAG)
        printed = " ".join(str(c.args) for c in r.orch.output.effect.call_args_list)
        assert "backup_db=auto" not in printed

    def test_the_insurance_dump_precedes_the_requested_restore(self, rig, tmp_path):
        """`--restore-db` still gets a dump of the CURRENT state first."""
        r = rig(switch=SwitchConfig(migrate=False, backup_db="auto"))
        r.orch.deploy(NEW_TAG, restore_db_dumps={SITE: tmp_path / "old.sql"})
        assert r.order.index("_backup_all") < r.order.index("_restore_db")

    def test_no_restore_dump_means_no_restore_call(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG)
        r.orch._restore_db.assert_not_called()


# ==================================================== deploy: the drain gate


class TestDrainAbortGate:
    def test_drain_timeout_aborts_the_deploy_and_resumes_the_workers(self, rig):
        r = rig(workers=WorkersConfig(drain_timeout=90), drain_workers=False)
        with pytest.raises(DeployError) as exc:
            r.orch.deploy(NEW_TAG)
        assert "Drain timed out after 90s" in str(exc.value)
        r.orch.resume_workers.assert_called_once()

    def test_drain_timeout_refuses_backup_migrate_and_swap(self, rig):
        r = rig(drain_workers=False)
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        r.orch._backup_all.assert_not_called()
        r.orch._migrate.assert_not_called()
        r.orch._rolling_swap.assert_not_called()
        r.orch.docker.compose.up.assert_not_called()
        r.orch._record.assert_not_called()

    def test_drain_timeout_unwinds_the_compose_repin_and_the_page(self, rig):
        r = rig(drain_workers=False)
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        r.orch._restore_compose.assert_called_once_with({"snap": b"x"})
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]

    def test_switch_names_both_no_drain_and_bench_config_as_its_escape(self, rig):
        """A full drain (`drain=True`) that hits an unreachable queue names both the per-run
        escape (`--no-drain`) and the permanent one (`[workers].drain = false`)."""
        r = rig()
        r.orch.deploy(NEW_TAG)
        _, kwargs = r.orch.drain_workers.call_args
        assert kwargs["escape"] == (
            "re-run with --no-drain, or set \\[workers].drain = false, to proceed and "
            "interrupt whatever the workers are doing."
        )


class TestSwitchNoDrain:
    """``--no-drain`` suspends immediately (no wait) instead of draining, and only when
    ``[workers].drain`` allows a drain at all -- ``[workers].drain = false`` keeps today's
    no-suspend-at-all behaviour regardless of the flag."""

    def test_no_drain_suspends_without_waiting_and_leaves_the_interrupt_to_the_swap(self, rig):
        r = rig(switch=SwitchConfig(migrate=False))
        r.orch.deploy(NEW_TAG, drain=False)
        r.orch.drain_workers.assert_not_called()
        r.orch.suspend_workers_now.assert_called_once()
        r.orch.bench.restart_workers_containers_services.assert_not_called()
        warning = r.orch.output.warning.call_args[0][0]
        assert "WITHOUT draining" in warning
        assert "swap" in warning

    def test_no_drain_interrupts_workers_before_migrate_starts(self, rig):
        r = rig(switch=SwitchConfig(migrate=True))
        r.orch.deploy(NEW_TAG, drain=False)
        r.orch.bench.restart_workers_containers_services.assert_called_once_with(recreate=False, force=False)
        order = r.order
        assert order.index("suspend_workers_now") < order.index("restart_workers_containers_services")
        assert order.index("restart_workers_containers_services") < order.index("_migrate")
        warning = r.orch.output.warning.call_args[0][0]
        assert "before migration starts" in warning
        assert "SIGINT" in warning

    def test_no_drain_is_a_noop_when_the_config_disables_drain_entirely(self, rig):
        r = rig(workers=WorkersConfig(drain=False))
        r.orch.deploy(NEW_TAG, drain=False)
        r.orch.suspend_workers_now.assert_not_called()
        r.orch.bench.restart_workers_containers_services.assert_not_called()
        r.orch.drain_workers.assert_called_once()

    def test_drain_true_takes_the_full_drain_path_unchanged(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG)
        r.orch.drain_workers.assert_called_once()
        r.orch.suspend_workers_now.assert_not_called()



# ================================================ deploy: pre-swap abort path


class TestPreSwapAbort:
    def test_a_failing_pre_restart_hook_restores_compose_and_drops_the_page(self, rig):
        r = rig(_run_container_hook={"side_effect": [None, None, DeployError("hook exploded")]})
        with pytest.raises(DeployError, match="hook exploded"):
            r.orch.deploy(NEW_TAG)
        r.orch._restore_compose.assert_called_once_with({"snap": b"x"})
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]
        r.orch._rolling_swap.assert_not_called()
        r.orch._record.assert_not_called()

    def test_abort_skips_the_maintenance_reset_when_nothing_is_running(self, rig):
        r = rig(
            running=False,
            switch=SwitchConfig(migrate=False),
            _run_container_hook={"side_effect": DeployError("hook exploded")},
        )
        with pytest.raises(DeployError, match="hook exploded"):
            r.orch.deploy(NEW_TAG)
        r.orch._restore_compose.assert_called_once()
        r.orch.set_maintenance_mode.assert_not_called()

    def test_a_pre_swap_abort_always_un_suspends_the_workers(self, rig):
        """A drained deploy that aborts must not leave RQ suspended.

        `drain_workers` suspends RQ through a PERSISTENT Redis key, so an abort path that skips the
        resume leaves the bench processing no background jobs at all -- no scheduled jobs, no
        emails, no backups -- while the site itself looks healthy and nothing on screen explains it.
        The site being back up is not enough; the workers have to be running too.
        """
        r = rig(_run_container_hook={"side_effect": [None, None, DeployError("hook exploded")]})
        with pytest.raises(DeployError, match="hook exploded"):
            r.orch.deploy(NEW_TAG)

        r.orch.resume_workers.assert_called()

    def test_the_resume_happens_even_when_nothing_is_running(self, rig):
        """The maintenance reset is skipped when frappe is down; the resume must not be."""
        r = rig(
            running=False,
            switch=SwitchConfig(migrate=False),
            _run_container_hook={"side_effect": DeployError("hook exploded")},
        )
        with pytest.raises(DeployError, match="hook exploded"):
            r.orch.deploy(NEW_TAG)

        r.orch.set_maintenance_mode.assert_not_called()
        r.orch.resume_workers.assert_called()

    def test_a_failing_backup_is_not_swallowed(self, rig):
        r = rig(_backup_all={"side_effect": OSError("disk full")})
        with pytest.raises(OSError, match="disk full"):
            r.orch.deploy(NEW_TAG)
        r.orch._restore_compose.assert_called_once()
        r.orch._migrate.assert_not_called()


class TestRenderInsideTheRestoreWindow:
    """Should-fix 4: the compose re-render/worker pin used to write the new image to disk
    BEFORE the park was recorded and OUTSIDE the try whose handler restores the snapshots. A
    kill or error in that exact window left a silently re-pinned compose with nothing on disk
    saying so. The render now runs inside that try, and the park is recorded before it."""

    def test_a_render_failure_is_caught_by_the_compose_restore_handler(self, rig):
        """What this fixes: a render that used to run OUTSIDE the try would propagate an
        exception straight past `_restore_compose`, leaving the new image pinned with no
        revert at all."""
        r = rig()
        r.orch.docker_ops.render_image_compose.side_effect = OSError("disk full")
        with pytest.raises(OSError, match="disk full"):
            r.orch.deploy(NEW_TAG)
        r.orch._restore_compose.assert_called_once_with({"snap": b"x"})
        r.orch.resume_workers.assert_called()

    def test_the_park_is_recorded_before_the_render_touches_disk(self, rig):
        order: list[str] = []
        r = rig()
        r.orch.config.export_to_toml = MagicMock(side_effect=lambda *_a, **_k: order.append("begin_in_progress"))
        r.orch.docker_ops.render_image_compose.side_effect = lambda *_a, **_k: order.append("render")
        r.orch.deploy(NEW_TAG)
        assert order[:2] == ["begin_in_progress", "render"]


# ================================================== deploy: migrate failure


class TestMigrateFailure:
    def test_migrate_failure_keeps_the_old_image_and_never_swaps(self, rig):
        r = rig(_migrate={"side_effect": docker_error("patch blew up")}, deployments=_current_state(OLD_TAG))
        with pytest.raises(DeployError) as exc:
            r.orch.deploy(NEW_TAG)
        assert f"kept old image ({OLD_TAG})" in str(exc.value)
        assert "no swap performed" in str(exc.value)
        r.orch._rolling_swap.assert_not_called()
        r.orch._restore_compose.assert_called_once_with({"snap": b"x"})
        r.orch._record.assert_not_called()

    def test_migrate_failure_without_a_previous_image_says_dev_mount(self, rig):
        r = rig(_migrate={"side_effect": docker_error("patch blew up")})
        with pytest.raises(DeployError, match=r"kept old image \(dev/mount\)"):
            r.orch.deploy(NEW_TAG)

    def test_migrate_failure_notifies_instead_of_running_success_hooks(self, rig):
        r = rig(_migrate={"side_effect": docker_error("patch blew up")})
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        r.orch._notify_after_migrate.assert_called_once_with(NEW_TAG)
        phases = [phase for _n, phase, _v in r.hook_phases()]
        assert "after_migrate" not in phases
        assert "host_after_migrate" not in phases
        # after_switch fires from deploy's finally, but only when configured; this rig wires no
        # hooks, so the migrate-failure path shows just the before_migrate pair.
        assert phases == ["host_before_migrate", "before_migrate"]

    def test_migrate_failure_marks_the_status_for_the_hook_env(self, rig):
        r = rig(_migrate={"side_effect": docker_error("patch blew up")})
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        assert r.orch._migrate_status == "failed"

    def test_rollback_db_restores_the_insurance_dump_on_migrate_failure(self, rig):
        r = rig(
            switch=SwitchConfig(migrate=True, backup_db=True, rollback_db=True),
            _migrate={"side_effect": docker_error("patch blew up")},
        )
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        r.orch._restore_db.assert_called_once_with(SITE, r.backups[SITE])

    def test_rollback_db_off_leaves_the_database_alone(self, rig):
        r = rig(
            switch=SwitchConfig(migrate=True, rollback_db=False),
            _migrate={"side_effect": docker_error("patch blew up")},
        )
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        r.orch._restore_db.assert_not_called()

    def test_an_incomplete_auto_backup_never_reaches_migrate(self, rig):
        """``backup_db = 'auto'`` deciding to dump (a real migrate, here) counts as asking for one
        exactly like ``backup_db = true`` (see test_deploy_backup_insurance.py): an empty result
        aborts at the backup step, so ``_migrate``'s side effect below is never reached and
        ``rollback_db`` has nothing left to act on."""
        r = rig(
            switch=SwitchConfig(migrate=True, backup_db="auto", rollback_db=True),
            _migrate={"side_effect": docker_error("patch blew up")},
            _backup_all={"return_value": {}},
        )
        with pytest.raises(DeployError, match="this switch migrates"):
            r.orch.deploy(NEW_TAG)
        r.orch._migrate.assert_not_called()
        r.orch._restore_db.assert_not_called()

    def test_an_incomplete_carried_backup_dir_also_refuses_to_migrate(self, rig):
        """Should-fix 6: finishing a parked switch (same target image, reusing the dumps
        under its carried ``in_progress.backup_dir``) applies the SAME 'no dump for a site
        + this switch migrates -> refuse' check the fresh-dump branch already had -- before
        this fix, a finish run with an incomplete carried set sailed straight into migrate."""
        ip = InProgressDeploy(
            app_image=NEW_TAG,
            from_image=OLD_TAG,
            started_at="t0",
            phase="prepare",
            backup_dir="/backups/deploy-old",
        )
        r = rig(switch=SwitchConfig(migrate=True, backup_db=True), deployments=Deployments(in_progress=ip))
        r.orch.backups_from = MagicMock(return_value={})
        with pytest.raises(DeployError, match=f"No database backup for {SITE}, and this switch migrates"):
            r.orch.deploy(NEW_TAG)
        r.orch.backups_from.assert_called_once_with("/backups/deploy-old")
        r.orch._migrate.assert_not_called()
        r.orch._backup_all.assert_not_called()

    def test_a_migrate_killed_by_its_timeout_takes_the_migrate_failure_path(self, rig):
        """``_migrate`` reports a ``migrate_timeout`` kill as a DeployError, not a
        DockerException. It must still land on THIS handler -- notify + rollback_db -- and not
        fall through to the generic pre-swap abort, which does neither."""
        r = rig(
            switch=SwitchConfig(migrate=True, backup_db=True, rollback_db=True),
            _migrate={"side_effect": DeployError("Migration exceeded [switch].migrate_timeout (42s)")},
        )
        with pytest.raises(DeployError, match="migrate_timeout"):
            r.orch.deploy(NEW_TAG)
        r.orch._notify_after_migrate.assert_called_once_with(NEW_TAG)
        r.orch._restore_db.assert_called_once_with(SITE, r.backups[SITE])
        r.orch._rolling_swap.assert_not_called()
        assert r.orch._migrate_status == "failed"

    def test_a_declined_external_restore_never_masks_the_migrate_error(self, rig):
        r = rig(
            switch=SwitchConfig(migrate=True, backup_db=True, rollback_db=True),
            _migrate={"side_effect": docker_error("patch blew up")},
            _restore_db={"side_effect": RestoreNotConfirmed("not typed")},
        )
        with pytest.raises(DeployError, match="Migration failed") as exc:
            r.orch.deploy(NEW_TAG)
        assert not isinstance(exc.value, RestoreNotConfirmed)
        assert any("not typed" in str(c.args) for c in r.orch.output.warning.call_args_list)


class TestMigrateInterrupt:
    """A Ctrl-C while `_migrate`'s one-shot container is running: the child shares fmx's process
    group, so the SIGINT can kill IT first and surface as a DockerException instead of (or
    before) a KeyboardInterrupt in this thread. Both orders must land the same way: the usual
    pre-swap unwind, a message naming the site and the old image, and a bare KeyboardInterrupt
    propagating out (the CLI's uncaught-interrupt path is what turns that into exit 130 -- see
    ``_run_app``/``cli_entrypoint`` in frappe_manager/main.py, which never converts it to a
    FrappeManagerException)."""

    def _interrupt_rig(self, rig, *, error=None, deployments=None, switch=None):
        r = rig(deployments=deployments, switch=switch)
        del r.orch._migrate  # the real _migrate is what threads the interrupted site through
        r.orch.docker.compose.run = MagicMock(side_effect=error or KeyboardInterrupt())
        return r

    def test_a_sigint_coded_docker_exception_parks_instead_of_a_clean_abort(self, rig):
        """The site was marked 'started' before ``docker.compose.run`` ran, so the switch is
        PARKED: compose still reverts, but the page stays up and the workers stay suspended, and
        the printed report is the approved parked one, not the old clean-abort message."""
        error = DockerException(["docker", "compose", "run"], SubprocessOutput(["^C"], [], ["^C"], 130))
        r = self._interrupt_rig(rig, error=error, deployments=_current_state(OLD_TAG))
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        errors = " ".join(str(c.args) for c in r.orch.output.display_error.call_args_list)
        assert f"The switch to {NEW_TAG} stopped while migrating {SITE}." in errors
        assert "What failed: interrupted (Ctrl-C)." in errors
        assert "parked: maintenance page on, workers stopped, jobs wait in redis" in errors
        assert "Interrupted while migrating" not in errors
        r.orch._restore_compose.assert_called_once()
        r.orch.set_maintenance_mode.assert_called_once_with(1, enable_confirm_required=True)
        r.orch.resume_workers.assert_not_called()
        suggestions = " ".join(str(c.args) for c in r.orch.output.print.call_args_list)
        assert f"fmx switch mybench {NEW_TAG}" in suggestions
        assert "fmx switch mybench --previous --restore-db" in suggestions
        assert "fmx switch mybench --dismiss" in suggestions

    def test_a_migrate_only_park_leaves_restore_db_dir_unset(self, rig):
        """S7's exact shape: a plain migrate failure (no ``--restore-db`` in play at all,
        i.e. a switch killed outright mid-migrate) must not touch `restore_db_dir` -- that
        field names only the operator's OWN requested dump, recorded solely where
        `restore_db_dumps` is non-empty. `restore_db_requested` becomes explicitly False
        (not left unset), PROVING a later `--previous --restore-db` may fall back to
        `backup_dir` instead of refusing."""
        error = DockerException(["docker", "compose", "run"], SubprocessOutput(["^C"], [], ["^C"], 130))
        r = self._interrupt_rig(rig, error=error, deployments=_current_state(OLD_TAG))
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        ip = r.orch.config.deployments.in_progress
        assert ip is not None
        assert ip.restore_db_dir is None
        assert ip.restore_db_requested is False
        assert ip.backup_dir is not None

    def test_a_sigint_parked_abort_also_pins_workers_back_to_the_old_image(self, rig):
        """The generic pre-swap handler (`except BaseException`) reverts the compose files via
        `_restore_compose` AND re-pins the workers via `_pin_workers(old_image, ...)` -- the SAME
        guard `_abort_rolling` applies, now here too: a park surviving this (schema moved) must
        not leave the record still naming the image this attempt never actually brought up."""
        error = DockerException(["docker", "compose", "run"], SubprocessOutput(["^C"], [], ["^C"], 130))
        r = self._interrupt_rig(rig, error=error, deployments=_current_state(OLD_TAG))
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        assert r.orch._pin_workers.call_args_list[-1].args == (OLD_TAG, OLD_NGINX_TAG)

    def test_a_bare_keyboardinterrupt_in_this_thread_parks_identically(self, rig):
        r = self._interrupt_rig(rig, deployments=_current_state(OLD_TAG))
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        errors = " ".join(str(c.args) for c in r.orch.output.display_error.call_args_list)
        assert f"The switch to {NEW_TAG} stopped while migrating {SITE}." in errors
        r.orch.resume_workers.assert_not_called()

    def test_a_bench_with_no_previous_image_still_parks(self, rig):
        r = self._interrupt_rig(rig)
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        errors = " ".join(str(c.args) for c in r.orch.output.display_error.call_args_list)
        assert f"The switch to {NEW_TAG} stopped while migrating {SITE}." in errors

    def test_a_custom_migrate_commands_interrupt_says_during_the_migration(self, rig):
        r = self._interrupt_rig(rig, switch=SwitchConfig(migrate_command="--site x migrate", migrate_timeout=0))
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        errors = " ".join(str(c.args) for c in r.orch.output.display_error.call_args_list)
        assert f"The switch to {NEW_TAG} stopped during the migration." in errors

    def test_an_interrupt_before_any_site_starts_is_a_clean_abort_not_a_park(self, rig):
        """No site was ever marked -- nothing moved, so this is an ordinary abort: the old
        clean-abort message, compose restored AND the page/workers unwound."""
        r = self._interrupt_rig(rig, deployments=_current_state(OLD_TAG))
        r.orch._mark_site = MagicMock()  # the real _migrate still calls it, but it does nothing
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        errors = " ".join(str(c.args) for c in r.orch.output.display_error.call_args_list)
        assert f"Interrupted while migrating {SITE}" in errors
        assert f"kept old image ({OLD_TAG})" in errors
        r.orch.resume_workers.assert_called_once()

    def test_classifies_as_halted_not_aborted(self, rig):
        """A migrate failure that never touched a schema fires `rolled_back`; an interrupt AFTER
        a site was marked 'started' is a PARK (schema may have moved), so it must classify as
        `halted`, never `aborted` (which means nothing changed) -- see P2c, 'every park sets the
        after_switch outcome to halted'. Nothing was notified or restored on this path either way:
        an interrupt skips both, park or not."""
        r = self._interrupt_rig(rig)
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        assert r.orch._deploy_outcome == "halted"
        r.orch._notify_after_migrate.assert_not_called()
        r.orch._restore_db.assert_not_called()


class TestNotifyAfterMigrate:
    """Failure-path notifications: container then host, never fatal."""

    def _notifier(self, tmp_path):
        hooks = SwitchHooks(after_migrate="notify-c", host=SwitchHookScripts(after_migrate="notify-h"))
        orch = make_orch(tmp_path, switch=SwitchConfig(hooks=hooks))
        orch._run_container_hook = MagicMock()
        orch._run_host_hook = MagicMock()
        return orch

    def test_container_hook_runs_before_the_host_hook(self, tmp_path):
        orch = self._notifier(tmp_path)
        orch._notify_after_migrate(NEW_TAG)
        orch._run_container_hook.assert_called_once_with("notify-c", "after_migrate", NEW_TAG)
        orch._run_host_hook.assert_called_once_with("notify-h", "host_after_migrate", NEW_TAG)

    def test_a_broken_notification_hook_cannot_mask_the_migrate_error(self, tmp_path):
        orch = self._notifier(tmp_path)
        orch._run_container_hook = MagicMock(side_effect=DeployError("notifier down"))
        orch._notify_after_migrate(NEW_TAG)  # must not raise
        orch._run_host_hook.assert_called_once()
        assert orch.output.warning.called


# ================================================== deploy: hook call points


class TestHookInvocationPoints:
    def test_every_phase_fires_with_its_configured_script_and_the_new_image(self, rig):
        hooks = SwitchHooks(
            before_migrate="c-bm",
            after_migrate="c-am",
            before_restart="c-br",
            after_restart="c-ar",
            host=SwitchHookScripts(
                before_migrate="h-bm",
                after_migrate="h-am",
                before_restart="h-br",
                after_restart="h-ar",
            ),
        )
        r = rig(switch=SwitchConfig(hooks=hooks))
        r.orch.deploy(NEW_TAG)
        assert r.hook_phases() == [
            ("_run_host_hook", "host_before_migrate", "h-bm"),
            ("_run_container_hook", "before_migrate", "c-bm"),
            ("_run_container_hook", "after_migrate", "c-am"),
            ("_run_host_hook", "host_after_migrate", "h-am"),
            ("_run_host_hook", "host_before_restart", "h-br"),
            ("_run_container_hook", "before_restart", "c-br"),
            ("_run_container_hook", "after_restart", "c-ar"),
            ("_run_host_hook", "host_after_restart", "h-ar"),
        ]
        assert all(call.args[2] == NEW_TAG for call in r.orch._run_host_hook.call_args_list)

    def test_migrate_hooks_do_not_fire_for_a_code_only_deploy(self, rig):
        r = rig(switch=SwitchConfig(migrate=False))
        r.orch.deploy(NEW_TAG)
        phases = [phase for _n, phase, _v in r.hook_phases()]
        assert phases == ["host_before_restart", "before_restart", "after_restart", "host_after_restart"]

    def test_after_restart_failure_still_records_and_clears_the_page(self, rig):
        """Post-swap: the new image IS live, so bookkeeping must stay truthful. B18: the deploy
        still commits, with the failed hook named on the record."""
        r = rig(_run_container_hook={"side_effect": [None, None, None, DeployError("post hook died")]})
        with pytest.raises(DeployError, match="post hook died"):
            r.orch.deploy(NEW_TAG)
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]
        r.orch._record.assert_called_once_with(
            NEW_TAG, "migrated", nginx_image=NEW_NGINX_TAG, backups=r.backups, hook_failed=["after_restart"]
        )
        r.orch._restore_compose.assert_not_called()

    def test_host_after_restart_failure_records_the_host_variant_name(self, rig):
        """B18: the container hook succeeding and the HOST one failing names 'host_after_restart',
        not 'after_restart' -- the record says which of the two actually failed."""
        r = rig(_run_host_hook={"side_effect": [None, None, None, DeployError("host post hook died")]})
        with pytest.raises(DeployError, match="host post hook died"):
            r.orch.deploy(NEW_TAG)
        r.orch._record.assert_called_once_with(
            NEW_TAG, "migrated", nginx_image=NEW_NGINX_TAG, backups=r.backups, hook_failed=["host_after_restart"]
        )

    def test_after_restart_failure_without_a_window_skips_the_maintenance_write(self, rig):
        r = rig(
            switch=SwitchConfig(migrate=False),
            _run_container_hook={"side_effect": [None, DeployError("post hook died")]},
        )
        with pytest.raises(DeployError, match="post hook died"):
            r.orch.deploy(NEW_TAG)
        r.orch.set_maintenance_mode.assert_not_called()
        r.orch._record.assert_called_once()


HOOK_RUNNER = "frappe_manager.site_manager.modules.deploy_orchestrator.run_command_with_exit_code"


class TestHookRunners:
    def test_empty_hook_value_is_a_noop_for_both_runners(self, tmp_path):
        orch = make_orch(tmp_path)
        orch._frappe_running = MagicMock(return_value=True)
        orch._exec_frappe = MagicMock()
        with patch("subprocess.run") as run:
            orch._run_host_hook(None, "before_restart", NEW_TAG)
            orch._run_host_hook("", "before_restart", NEW_TAG)
        run.assert_not_called()
        orch._run_container_hook(None, "before_restart", NEW_TAG)
        orch._exec_frappe.assert_not_called()

    def test_host_hook_runs_bash_from_the_bench_directory(self, tmp_path):
        orch = make_orch(tmp_path)
        with patch(HOOK_RUNNER, return_value=iter([])) as run:
            orch._run_host_hook("echo ok", "before_restart", NEW_TAG)
        (argv,), kwargs = run.call_args
        assert argv[0] == "bash"
        assert kwargs["cwd"] == str(orch.bench_path)
        # Streamed, so the hook's output reaches the terminal and the file as it is produced.
        assert kwargs["stream"] is True
        assert not Path(argv[1]).exists()  # the temp script is always removed

    def test_host_hook_script_carries_the_deploy_env(self, tmp_path):
        orch = make_orch(tmp_path)
        written = {}

        def _capture(argv, **_kw):
            written["body"] = Path(argv[1]).read_text()
            return iter([])

        with patch(HOOK_RUNNER, side_effect=_capture):
            orch._run_host_hook("echo hi", "before_restart", NEW_TAG)
        assert f"export SITE_NAME={SITE}" in written["body"]
        assert f"export DEPLOY_IMAGE={NEW_TAG}" in written["body"]
        assert f"export BENCH_PATH={orch.bench_path}" in written["body"]

    def test_hook_script_exports_the_migrate_outcome_and_both_log_paths(self, tmp_path):
        """``after_migrate`` fires on success AND failure, so the hook has to be told which one it is, and where the migrate output landed on both sides of the bind mount."""
        orch = make_orch(tmp_path)
        orch._migrate_status = "failed"
        orch._migrate_log_container = "/workspace/frappe-bench/logs/deploy-migrate-1.log"
        orch._migrate_log_host = orch.bench_path / "workspace" / "frappe-bench" / "logs" / "deploy-migrate-1.log"
        script = orch._hook_script("echo hi", NEW_TAG)
        assert "export MIGRATE_STATUS=failed" in script
        assert f"export MIGRATE_LOG_FILE={orch._migrate_log_container}" in script
        assert f"export MIGRATE_LOG_FILE_HOST={orch._migrate_log_host}" in script

    def test_hook_script_omits_the_migrate_vars_when_no_migrate_ran(self, tmp_path):
        script = make_orch(tmp_path)._hook_script("echo hi", NEW_TAG)
        assert "MIGRATE_STATUS" not in script
        assert "MIGRATE_LOG_FILE" not in script

    def test_host_hook_nonzero_exit_is_a_deploy_error_naming_the_code(self, tmp_path):
        """The hook's own output already reached the terminal and the file as it ran, so the
        error carries the exit code rather than a copy of stderr nobody else saw."""
        from frappe_manager.docker import DockerException
        from frappe_manager.docker.subprocess_output import SubprocessOutput

        orch = make_orch(tmp_path)
        failure = DockerException(["bash"], SubprocessOutput([], [], [], 7))
        with (
            patch(HOOK_RUNNER, side_effect=failure),
            pytest.raises(DeployError, match=r"before_restart hook \(host\) failed \(exit 7\)"),
        ):
            orch._run_host_hook("false", "before_restart", NEW_TAG)

    def test_container_hook_is_skipped_when_no_container_is_running(self, tmp_path):
        orch = make_orch(tmp_path)
        orch._frappe_running = MagicMock(return_value=False)
        orch._exec_frappe = MagicMock()
        orch._run_container_hook("echo hi", "before_restart", NEW_TAG)
        orch._exec_frappe.assert_not_called()
        assert orch.output.warning.called

    def test_container_hook_execs_a_script_dropped_in_the_bind_mounted_logs_dir(self, tmp_path):
        orch = make_orch(tmp_path)
        orch._frappe_running = MagicMock(return_value=True)
        seen = {}

        def _exec(command, **_kw):
            seen["command"] = command
            host = orch.bench_path / "workspace" / "frappe-bench" / "logs" / command.split("/")[-1]
            seen["body"] = host.read_text()
            return SimpleNamespace(stdout=["done"])

        orch._exec_frappe = MagicMock(side_effect=_exec)
        orch._run_container_hook("echo hi", "before_restart", NEW_TAG)
        assert seen["command"].startswith("bash /workspace/frappe-bench/logs/.fm_hook_before_restart_")
        assert f"export DEPLOY_IMAGE={NEW_TAG}" in seen["body"]
        leftovers = list((orch.bench_path / "workspace" / "frappe-bench" / "logs").glob(".fm_hook_*"))
        assert leftovers == []

    def test_container_hook_failure_is_a_deploy_error_and_still_cleans_up(self, tmp_path):
        orch = make_orch(tmp_path)
        orch._frappe_running = MagicMock(return_value=True)
        orch._exec_frappe = MagicMock(side_effect=docker_error("exit 1"))
        with pytest.raises(DeployError, match=r"before_restart hook \(container\) failed"):
            orch._run_container_hook("echo hi", "before_restart", NEW_TAG)
        leftovers = list((orch.bench_path / "workspace" / "frappe-bench" / "logs").glob(".fm_hook_*"))
        assert leftovers == []


# ========================================================= deploy: the swap


class TestSwapSelection:
    def test_migrate_under_the_maintenance_window_still_rolls(self, rig):
        r = rig(switch=SwitchConfig(migrate=True))
        r.orch.deploy(NEW_TAG)
        r.orch._rolling_swap.assert_called_once_with(NEW_TAG, NEW_NGINX_TAG, None, None, {"snap": b"x"})
        r.orch.docker.compose.up.assert_not_called()
        r.orch._ensure_nginx.assert_not_called()

    def test_never_mode_rolls_without_the_window(self, rig):
        r = rig(switch=SwitchConfig(migrate=True, maintenance="never"))
        r.orch.deploy(NEW_TAG)
        r.orch._rolling_swap.assert_called_once()

    def test_no_rolling_override_forces_the_recreate_swap(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG, rolling=False)
        r.orch._rolling_swap.assert_not_called()
        r.orch.docker.compose.up.assert_called_once()

    def test_recreate_swap_runs_compose_up_unstreamed(self, rig):
        """`stream=False` makes this call return a `SubprocessOutput` the retry/health logic can
        inspect immediately; `stream=True` hands back an unconsumed generator nothing here reads,
        so the swap would never actually start."""
        r = rig()
        r.orch.deploy(NEW_TAG, rolling=False)
        r.orch.docker.compose.up.assert_called_once_with(services=[], detach=True, pull="never", stream=False)

    def test_rolling_override_forces_rolling_for_a_bare_migrate(self, rig):
        r = rig(switch=SwitchConfig(migrate=True))
        r.orch.deploy(NEW_TAG, rolling=True)
        r.orch._rolling_swap.assert_called_once()

    def test_rolling_needs_a_running_web_tier_and_says_so(self, rig):
        r = rig(running=False, switch=SwitchConfig(migrate=False))
        r.orch.deploy(NEW_TAG, rolling=True)
        r.orch._rolling_swap.assert_not_called()
        r.orch.docker.compose.up.assert_called_once()
        assert any("no running web to swap alongside" in str(c.args) for c in r.orch.output.warning.call_args_list)

    def test_rolling_swap_is_handed_the_old_image_and_the_snapshots(self, rig):
        r = rig(deployments=_current_state(OLD_TAG))
        r.orch.deploy(NEW_TAG)
        r.orch._rolling_swap.assert_called_once_with(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"snap": b"x"})

    def test_a_stuck_rolling_render_forces_recreate_swap_instead_of_resuming(self, rig):
        """`fmx switch <bench> <image>` resuming a park an earlier rolling swap left mid-flight:
        frappe/nginx are already scaled with no `container_name`, so `_rolling_swap` could not
        tell its own new replica apart from the one already there. This run must route to the
        recreate-swap instead -- its own canonical render reduces the stuck pair back to one
        container per service -- rather than retrying into the same dead end."""
        r = rig(deployments=_current_state(OLD_TAG))
        r.orch.compose.get_services_list.return_value = ["frappe", "nginx", "socketio"]
        r.orch.compose.yml = {
            "services": {"frappe": {}, "nginx": {}, "socketio": {"container_name": "shop-socketio"}}
        }
        r.orch.deploy(NEW_TAG)
        r.orch._rolling_swap.assert_not_called()
        r.orch.docker.compose.up.assert_called_once()
        assert any("rolling switch was interrupted" in str(c.args) for c in r.orch.output.warning.call_args_list)


# ================================================ deploy: swap failure unwind


class TestSwapFailureUnwind:
    """A failure IN the swap is an abort window too: page off, workers back.

    The pre-swap handler's ``try`` closes before the swap runs, so a swap that raises (a rolling
    swap refusing after an unhealthy new replica, a recreate ``compose up`` that cannot start)
    escaped with ``maintenance_mode`` still 1 and RQ still suspended: the surviving OLD stack
    served 503 to every visitor while the CLI reported that the old image was kept -- the exact
    opposite of "zero downtime even on a failed rolling deploy".
    """

    def test_rolling_swap_failure_clears_maintenance_and_resumes_workers(self, rig):
        r = rig(_rolling_swap={"side_effect": DeployError("new frappe replica failed health check")})
        with pytest.raises(DeployError, match="new frappe replica failed health check"):
            r.orch.deploy(NEW_TAG)
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]
        r.orch.resume_workers.assert_called()
        r.orch._record.assert_not_called()

    def test_the_swap_window_leaves_the_compose_to_the_swap_itself(self, rig):
        """Only the page and the workers unwind here: the rolling swap's own ``_abort_rolling``
        already restored the canonical compose, and a recreate swap is pinned to the image it
        brought up."""
        r = rig(_rolling_swap={"side_effect": DeployError("boom")})
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        r.orch._restore_compose.assert_not_called()

    def test_a_failing_recreate_swap_also_drops_the_page_and_resumes(self, rig):
        r = rig(compose_up={"side_effect": docker_error("no such image")})
        with pytest.raises(DockerException):
            r.orch.deploy(NEW_TAG, rolling=False)
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]
        r.orch.resume_workers.assert_called()
        r.orch._record.assert_not_called()

    def test_a_swap_failure_with_nothing_running_still_resumes_the_workers(self, rig):
        """No web to 503 (nothing running, so the window never opened), but the drain's
        PERSISTENT RQ suspend still has to be lifted."""
        r = rig(running=False, switch=SwitchConfig(migrate=False), compose_up={"side_effect": docker_error("boom")})
        with pytest.raises(DockerException):
            r.orch.deploy(NEW_TAG)
        r.orch.set_maintenance_mode.assert_not_called()
        r.orch.resume_workers.assert_called()


# ================================ deploy: socketio/schedule bring-up failure


class TestBackgroundTierSwapFailure:
    """A rolling swap's socketio/schedule bring-up failing after the web tier already
    committed to new_image must get the SAME recovery a failed health check uses, not
    the generic swap handler's maintenance-only unwind above -- that would leave the
    bench on new_image with neither service running and nothing but a 502 to show for
    it (measured live on alok: exit 0, "Deployed", socketio and schedule both gone).
    """

    def _failure(self, service="socketio", image=NEW_TAG):
        return BackgroundTierSwapError(f"{service} failed to come up on {image}: boom")

    def test_unmigrated_failure_rolls_back_to_the_previous_image(self, rig):
        r = rig(deployments=_current_state(OLD_TAG), _rolling_swap={"side_effect": self._failure()})
        with pytest.raises(DeployError, match=f"socketio failed to come up.*rolled back to {OLD_TAG}"):
            r.orch.deploy(NEW_TAG)
        r.orch.rollback.assert_called_once_with(OLD_TAG, OLD_NGINX_TAG, restore_db_dumps=None, quiesced=True)
        assert r.orch._deploy_outcome == "rolled_back"
        assert r.orch._rollback_reason == "background_tier_failed"

    def test_unmigrated_failure_with_rollback_disabled_halts_on_the_new_image(self, rig):
        r = rig(
            switch=SwitchConfig(migrate=False, rollback_image=False),
            deployments=_current_state(OLD_TAG),
            _rolling_swap={"side_effect": self._failure("schedule")},
        )
        with pytest.raises(DeployError, match=r"schedule failed to come up.*rollback is disabled"):
            r.orch.deploy(NEW_TAG)
        r.orch.rollback.assert_not_called()
        r.orch._record.assert_called_once_with(NEW_TAG, "halted", nginx_image=NEW_NGINX_TAG)
        assert r.orch._deploy_outcome == "halted"

    def test_unmigrated_failure_with_no_previous_image_says_so(self, rig):
        r = rig(_rolling_swap={"side_effect": self._failure()})
        with pytest.raises(DeployError, match="there is no previous image to roll back to"):
            r.orch.deploy(NEW_TAG)
        r.orch.rollback.assert_not_called()

    def test_a_migrated_failure_parks_instead_of_rolling_back(self, rig):
        r = rig(deployments=_current_state(OLD_TAG), _rolling_swap={"side_effect": self._failure()})
        r.orch._schema_moved = MagicMock(return_value=True)
        with pytest.raises(DeployError) as excinfo:
            r.orch.deploy(NEW_TAG)
        assert "parked" in str(excinfo.value)
        assert "socketio failed to come up" in str(excinfo.value)
        r.orch.rollback.assert_not_called()
        r.orch.resume_workers.assert_not_called()
        assert r.orch._deploy_outcome == "halted"


# =================================== deploy: --json failure details (outcome/parked/image/stage)


class TestSwitchFailureJsonDetails:
    """`fmx switch --json` on a failure: `main.py` renders whatever `.details` dict lands on the
    propagating exception, built by `DeployOrchestrator._switch_failure_details` inside
    `deploy()`'s own except block (see deploy_orchestrator.py). These pin the three shapes an
    agent reading `--json` output needs to tell apart: rolled back, parked, and aborted before
    anything changed.
    """

    def _failure(self, service="socketio", image=NEW_TAG):
        return BackgroundTierSwapError(f"{service} failed to come up on {image}: boom")

    def test_a_rollback_reports_the_restored_old_image_not_parked(self, rig):
        """A rolled-back failure's `image` must name the OLD image now actually running, not NEW_TAG."""
        r = rig(deployments=_current_state(OLD_TAG), _rolling_swap={"side_effect": self._failure()})
        with pytest.raises(DeployError) as exc:
            r.orch.deploy(NEW_TAG)
        assert exc.value.details == {
            "outcome": "rolled_back",
            "parked": False,
            "maintenance": False,
            "stage": "swap",
            "image": OLD_TAG,
        }

    def test_a_park_reports_the_swapped_new_image_and_phase_not_the_recorded_current(self, rig):
        """Parked mid-swap: `current` still names OLD_TAG (parking's own contract), but the web
        containers already swapped -- `image` must say NEW_TAG, the one actually running now."""
        r = rig(deployments=_current_state(OLD_TAG), _rolling_swap={"side_effect": self._failure()})
        r.orch._schema_moved = MagicMock(return_value=True)
        with pytest.raises(DeployError) as exc:
            r.orch.deploy(NEW_TAG)
        assert exc.value.details == {
            "outcome": "halted",
            "parked": True,
            "maintenance": True,
            "stage": "swap",
            "image": NEW_TAG,
            "sites_migrated": {"done": [], "in_progress": []},
        }

    def test_a_park_with_the_window_off_reports_no_maintenance_page(self, rig):
        """`maintenance` is whether a page is UP, never a restatement of `parked`: under
        `[switch].maintenance = never` a parked bench is still serving traffic."""
        r = rig(deployments=_current_state(OLD_TAG), _rolling_swap={"side_effect": self._failure()})
        r.orch._schema_moved = MagicMock(return_value=True)
        with pytest.raises(DeployError) as exc:
            r.orch.deploy(NEW_TAG, maintenance_override="never")
        assert exc.value.details["parked"] is True
        assert exc.value.details["maintenance"] is False

    def test_an_early_abort_before_any_write_reports_no_stage_and_no_image(self, rig):
        """The pre-flight boot check fails before `_begin_in_progress` ever runs: nothing to park,
        nothing swapped, so `stage` is omitted and `image` is whatever `current` already was (here
        nothing -- the bench had never deployed)."""
        r = rig(preflight_run={"side_effect": docker_error("no such image")})
        with pytest.raises(DeployError, match="Pre-flight boot check failed") as exc:
            r.orch.deploy(NEW_TAG)
        assert r.orch._deploy_outcome == "aborted"
        assert exc.value.details == {"outcome": "aborted", "parked": False, "maintenance": False, "image": None}


# ============================================ deploy: Ctrl-C mid-switch unwinds too


class TestInterruptUnwind:
    """KeyboardInterrupt is a BaseException, not an Exception: `except Exception` never sees it,
    so a Ctrl-C after the compose was re-pinned used to skip straight past `_restore_compose` and
    `_unwind_maintenance` to `deploy()`'s bare `finally`, leaving maintenance ON with nothing
    unwound and nothing recorded. These pin that an interrupt unwinds exactly like any other
    abort, in both abort windows, and is never swallowed -- it still comes back out as an
    interrupt, not a reported success and not an ordinary DeployError.
    """

    def test_a_pre_swap_interrupt_restores_compose_and_drops_the_page(self, rig):
        r = rig(_run_container_hook={"side_effect": [None, None, KeyboardInterrupt()]})
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        r.orch._restore_compose.assert_called_once_with({"snap": b"x"})
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]
        r.orch.resume_workers.assert_called()
        r.orch._rolling_swap.assert_not_called()
        r.orch._record.assert_not_called()

    def test_a_swap_window_interrupt_drops_the_page_and_resumes(self, rig):
        r = rig(_rolling_swap={"side_effect": KeyboardInterrupt()})
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [1, 0]
        r.orch.resume_workers.assert_called()
        r.orch._record.assert_not_called()
        # Left to the swap's own `_abort_rolling`, same as any other swap-window failure.
        r.orch._restore_compose.assert_not_called()

    def test_an_interrupt_classifies_as_aborted_not_succeeded(self, rig):
        r = rig(_run_container_hook={"side_effect": [None, None, KeyboardInterrupt()]})
        with pytest.raises(KeyboardInterrupt):
            r.orch.deploy(NEW_TAG)
        assert r.orch._deploy_outcome == "aborted"


# =================================================== deploy: the health gate


class TestHealthGate:
    def test_unhealthy_new_image_rolls_back_to_the_previous_image(self, rig):
        r = rig(deployments=_current_state(OLD_TAG), _health_check=False)
        pattern = rf"failed health check \(last answer: no answer\); rolled back to {OLD_TAG}"
        with pytest.raises(DeployError, match=pattern):
            r.orch.deploy(NEW_TAG)
        r.orch.rollback.assert_called_once_with(OLD_TAG, OLD_NGINX_TAG, restore_db_dumps=None, quiesced=True)

    def test_rollback_db_hands_the_dump_to_the_rollback(self, rig):
        r = rig(
            switch=SwitchConfig(backup_db=True, rollback_db=True),
            deployments=_current_state(OLD_TAG),
            _health_check=False,
        )
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        r.orch.rollback.assert_called_once_with(OLD_TAG, OLD_NGINX_TAG, restore_db_dumps=r.backups, quiesced=True)

    def test_maintenance_never_hands_the_rollback_an_unquiesced_dump(self, rig):
        """The backup taken under `[switch].maintenance = never` kept the site writing straight
        through it; the rollback this health-gate failure triggers must say so, not claim the
        same guarantee a page-protected dump gets."""
        r = rig(
            switch=SwitchConfig(backup_db=True, rollback_db=True, maintenance="never"),
            deployments=_current_state(OLD_TAG),
            _health_check=False,
        )
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        r.orch.rollback.assert_called_once_with(OLD_TAG, OLD_NGINX_TAG, restore_db_dumps=r.backups, quiesced=False)

    def test_no_previous_image_halts_the_bench_in_maintenance(self, rig):
        r = rig(_health_check=False)
        with pytest.raises(DeployError, match="halted in maintenance mode"):
            r.orch.deploy(NEW_TAG)
        r.orch.rollback.assert_not_called()
        r.orch.set_maintenance_mode.assert_called_once_with(1, enable_confirm_required=True)

    def test_rollback_image_disabled_halts_rather_than_reverting(self, rig):
        r = rig(
            switch=SwitchConfig(rollback_image=False),
            deployments=_current_state(OLD_TAG),
            _health_check=False,
        )
        with pytest.raises(DeployError, match="halted in maintenance mode"):
            r.orch.deploy(NEW_TAG)
        r.orch.rollback.assert_not_called()

    def test_a_halted_health_gate_records_the_image_it_left_pinned(self, rig):
        """The compose is the new image and its containers are running it (see the sibling test
        below), so state must say so: deploy state is the rollback source of truth, and leaving it
        naming the OLD image made `fm info` disagree with docker for whoever picked up the
        incident."""
        r = rig(_health_check=False)
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        assert r.orch._record.call_args.args[0] == NEW_TAG

    def test_a_halt_with_rollback_disabled_does_not_claim_there_is_no_previous_image(self, rig):
        """One branch serves two causes. It said "no previous image to roll back to" even when a
        previous image existed and only the config had turned rollback off, sending the operator
        looking for a state that was never the problem."""
        r = rig(deployments=_current_state(OLD_TAG), switch=SwitchConfig(rollback_image=False), _health_check=False)

        with pytest.raises(DeployError) as excinfo:
            r.orch.deploy(NEW_TAG)

        assert "no previous image" not in str(excinfo.value)
        assert "rollback_image" in str(excinfo.value)
        assert any(OLD_TAG in s for s in excinfo.value.suggestions)

    def test_a_failed_health_gate_does_not_restore_the_compose(self, rig):
        """Post-swap: the compose IS the new image and the rollback re-pins it."""
        r = rig(deployments=_current_state(OLD_TAG), _health_check=False)
        with pytest.raises(DeployError):
            r.orch.deploy(NEW_TAG)
        r.orch._restore_compose.assert_not_called()

    def test_nginx_is_only_nudged_on_the_recreate_path(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG, rolling=False)
        r.orch._ensure_nginx.assert_called_once()

    def test_a_failed_nginx_restart_on_the_recreate_path_errors_instead_of_deployed(self, rig):
        """`_ensure_nginx` used to swallow its own failure entirely, so a dead nginx on the
        recreate path still got reported as "Deployed" with nothing serving the site.

        The message must name a command that actually recovers nginx in this exact state (image
        live, nginx down): `fmx restart --service nginx` refuses outright because the bench is
        not fully running (B20) -- only `fmx start` does, and it also handles a squatter on the
        container name by naming the `docker rm -f` that clears it."""
        r = rig(_ensure_nginx=(False, "boom"))
        with pytest.raises(DeployError, match=f"Could not start nginx for {r.orch.config.name}: boom") as excinfo:
            r.orch.deploy(NEW_TAG, rolling=False)
        assert all("New containers are healthy" not in str(c.args) for c in r.orch.output.info.call_args_list)
        assert all("Deployed" not in str(c.args) for c in r.orch.output.effect.call_args_list)
        r.orch._record.assert_called_once()
        message = str(excinfo.value)
        assert f"fmx start {r.orch.config.name}" in message
        assert "fmx restart" not in message
        assert f"docker rm -f fm__{r.orch.config.name}__nginx" in message

    def test_rollback_raising_before_its_own_record_still_clears_the_park(self, rig):
        """Schema never moved (no migrate reached): the auto-rollback this branch calls is
        deliberately minimal and can itself raise before reaching ITS OWN `_record` (a fetch or
        compose failure). That must not leave this run's `[deployments.in_progress]` behind --
        nothing moved, so there is nothing left for a person to decide about."""
        r = rig(
            switch=SwitchConfig(migrate=False),
            deployments=_current_state(OLD_TAG),
            _health_check=False,
            rollback={"side_effect": DeployError("rollback blew up")},
        )
        with pytest.raises(DeployError, match="rollback blew up"):
            r.orch.deploy(NEW_TAG)
        assert r.orch.config.deployments.in_progress is None


# ====================================================== deploy: finalize/record


class TestFinalizeAndRecord:
    def test_finalize_installs_merges_clears_cache_then_resumes(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG)
        order = r.order
        assert (
            order.index("_install_new_apps")
            < order.index("_apply_config_merges")
            < order.index("_exec_frappe")
            < order.index("resume_workers")
        )
        (command,), _ = r.orch._exec_frappe.call_args
        assert command.endswith(f"--site {SITE} clear-cache")
        r.orch._exec_frappe.assert_called_once()

    def test_finalize_clears_the_cache_for_every_site(self, rig):
        """The cache is keyed per schema, so a site whose cache still holds the OLD image's
        doctype meta serves stale definitions under the new code."""
        r = rig(site_names=[SITE, SITE2])
        r.orch.deploy(NEW_TAG)
        assert [a[0] for a, _k in r.calls("_exec_frappe")] == [
            f"{BENCH_BIN} --site {SITE} clear-cache",
            f"{BENCH_BIN} --site {SITE2} clear-cache",
        ]

    def test_one_sites_failing_clear_cache_does_not_skip_the_next(self, rig):
        """It is a warning, not a gate: the deploy is already live."""
        r = rig(site_names=[SITE, SITE2], _exec_frappe={"side_effect": [docker_error("no container"), None]})
        r.orch.deploy(NEW_TAG)
        assert [a[0] for a, _k in r.calls("_exec_frappe")] == [
            f"{BENCH_BIN} --site {SITE} clear-cache",
            f"{BENCH_BIN} --site {SITE2} clear-cache",
        ]
        r.orch._record.assert_called_once()

    def test_a_failing_clear_cache_only_warns(self, rig):
        r = rig(_exec_frappe={"side_effect": docker_error("no container")})
        r.orch.deploy(NEW_TAG)
        r.orch._record.assert_called_once()
        assert any("clear-cache failed" in str(c.args) for c in r.orch.output.warning.call_args_list)

    def test_record_carries_the_migrate_status_and_the_dump_path(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG)
        r.orch._record.assert_called_once_with(NEW_TAG, "migrated", nginx_image=NEW_NGINX_TAG, backups=r.backups)

    def test_prune_only_runs_when_keep_was_asked_for(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG)
        r.orch.prune_releases.assert_not_called()
        r.orch.deploy(NEW_TAG, prune_keep=3)
        r.orch.prune_releases.assert_called_once_with(keep=3)

    def test_prune_zero_is_still_a_request(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG, prune_keep=0)
        r.orch.prune_releases.assert_called_once_with(keep=0)

    def test_a_failing_prune_never_fails_a_good_deploy(self, rig):
        r = rig(prune_releases={"side_effect": RuntimeError("rmi refused")})
        r.orch.deploy(NEW_TAG, prune_keep=1)
        assert any("Release prune failed" in str(c.args) for c in r.orch.output.warning.call_args_list)

    def test_prune_runs_after_the_deploy_is_recorded(self, rig):
        r = rig()
        r.orch.deploy(NEW_TAG, prune_keep=2)
        assert r.order.index("_record") < r.order.index("prune_releases")

    def test_a_non_migrating_finalize_failure_clears_the_park_it_opened(self, rig):
        """``[switch].migrate=false``, ``install_apps=true``, and `bench install-app` fails: no
        site was ever marked, so `_schema_moved()` is False and this is NOT a park (B31 parks only
        when a schema moved). The ``[deployments.in_progress]`` this run's own `_begin_in_progress`
        wrote must not survive it -- stale, it blocks every later switch/start/restart/--previous
        as if the bench were still mid-migration."""
        r = rig(
            switch=SwitchConfig(migrate=False, install_apps=True),
            _install_new_apps={"side_effect": DeployError("Failed to install new app 'hrms'")},
        )
        with pytest.raises(DeployError, match="Failed to install new app"):
            r.orch.deploy(NEW_TAG)
        assert r.orch.config.deployments.in_progress is None
        r.orch.resume_workers.assert_called_once()

    def test_a_migrating_finalize_failure_parks_instead_of_resuming(self, rig):
        """B31: the other half of the non-migrating sibling above -- THIS run's own migrate
        moved a site's schema, so the same finishing-phase failure (`bench install-app`
        against an app the image carries with nothing real behind it) must park rather than
        clear the record and resume workers into a half-finished finalize. The park names the
        phase it stopped in (`finalize`, not `migrate`) and every site as migrated, since none
        were left untouched."""

        def _migrate_marks_moved(image):
            r.orch._mark_site(SITE, "started", image)
            r.orch._mark_site(SITE, "done", image)
            return True

        r = rig(
            switch=SwitchConfig(migrate=True, install_apps=True),
            _install_new_apps={"side_effect": DeployError("Failed to install new app 'fakeapp'")},
        )
        r.orch._migrate.side_effect = _migrate_marks_moved

        with pytest.raises(DeployError, match="Failed to install new app 'fakeapp'") as exc:
            r.orch.deploy(NEW_TAG)

        assert "stopped after migrating every site" in str(exc.value)
        assert r.orch.config.deployments.in_progress is not None
        assert r.orch.config.deployments.in_progress.phase == "finalize"
        r.orch.resume_workers.assert_not_called()


class TestParkedMessage:
    def test_a_site_whose_migration_failed_is_not_reported_as_migrated(self, rig):
        """A site marked started but never done failed mid-migration: the report names it as the
        one being migrated, separately from sites that finished, and carries the cause."""
        r = rig(site_names=[SITE, SITE2])
        r.orch.config.deployments = Deployments(
            in_progress=InProgressDeploy(
                app_image=NEW_TAG,
                from_image=OLD_TAG,
                started_at="t0",
                phase="migrate",
                sites={
                    SITE: SiteMigration(status="done", image=NEW_TAG),
                    SITE2: SiteMigration(status="started", image=NEW_TAG),
                },
            )
        )

        text, _ = r.orch._unfinished_switch_message(DeployError("bench migrate exited 1"))

        assert text.startswith(f"The switch to {NEW_TAG} stopped while migrating {SITE2}; {SITE} was migrated.")
        assert "What failed: bench migrate exited 1" in text

    def test_all_sites_wildcard_done_says_the_migration_finished(self, rig):
        """``[switch].migrate_command`` marks the single '*' entry 'done' when the one-shot
        run completes; the parked report must say so, not the generic 'during' wording."""
        r = rig(site_names=[SITE])
        r.orch.config.deployments = Deployments(
            in_progress=InProgressDeploy(
                app_image=NEW_TAG,
                from_image=OLD_TAG,
                started_at="t0",
                phase="migrate",
                all_sites=True,
                sites={"*": SiteMigration(status="done", image=NEW_TAG)},
            )
        )

        text, _ = r.orch._unfinished_switch_message(DeployError("after_restart hook exited 1"))

        assert text.startswith(f"The switch to {NEW_TAG} stopped after the migration finished.")

    def test_all_sites_wildcard_started_says_during_the_migration(self, rig):
        """The one-shot run was still in progress when it failed -- the '*' entry reads
        'started', and the unchanged 'during the migration' wording still applies."""
        r = rig(site_names=[SITE])
        r.orch.config.deployments = Deployments(
            in_progress=InProgressDeploy(
                app_image=NEW_TAG,
                from_image=OLD_TAG,
                started_at="t0",
                phase="migrate",
                all_sites=True,
                sites={"*": SiteMigration(status="started", image=NEW_TAG)},
            )
        )

        text, _ = r.orch._unfinished_switch_message(DeployError("bench migrate exited 1"))

        assert text.startswith(f"The switch to {NEW_TAG} stopped during the migration.")

    def test_all_sites_wildcard_absent_says_before_the_migration(self, rig):
        """Nothing ever marked the '*' entry -- the one-shot run never started -- so the
        report must say the switch stopped before the migration, not during it."""
        r = rig(site_names=[SITE])
        r.orch.config.deployments = Deployments(
            in_progress=InProgressDeploy(
                app_image=NEW_TAG,
                from_image=OLD_TAG,
                started_at="t0",
                phase="migrate",
                all_sites=True,
                sites={},
            )
        )

        text, _ = r.orch._unfinished_switch_message(DeployError("drain unavailable"))

        assert text.startswith(f"The switch to {NEW_TAG} stopped before the migration.")


class TestParkCarryOver:
    """Re-entering `deploy()` while `[deployments.in_progress]` is already set -- finishing a
    parked switch (same target image), or going back via `--previous --restore-db` (target is
    `from_image`) -- must CARRY the existing record forward rather than replace it."""

    def test_a_finish_run_carries_from_image_and_backup_dir_through_a_fresh_failure(self, rig):
        """A second failure on the finish run (here: the drain gate) must still read as PARKED,
        because the carried `sites` entry already shows a move -- and the parked report must
        still name the ORIGINAL `backup_dir`, not a blank one a reset record would show."""
        carried = InProgressDeploy(
            app_image=NEW_TAG,
            from_image=OLD_TAG,
            started_at="t0",
            phase="migrate",
            sites={SITE: SiteMigration(status="done", image=NEW_TAG)},
            backup_dir="/b/deploy-old",
        )
        r = rig(deployments=Deployments(in_progress=carried), drain_workers=False)

        with pytest.raises(DeployError) as exc:
            r.orch.deploy(NEW_TAG)

        assert "Backups from before the migration: /b/deploy-old/" in str(exc.value)
        assert "workers resumed" not in str(exc.value)
        ip = r.orch.config.deployments.in_progress
        assert ip is not None
        assert ip.from_image == OLD_TAG
        assert ip.backup_dir == "/b/deploy-old"

    def test_a_fresh_begin_in_progress_resets_a_carried_divergence(self, tmp_path):
        """A prior attempt's abort recorded a divergence (`worker_image` reverted away from its
        OWN target, `worker_pin_set=True`); a fresh finish/go-back run must start this run's own
        forward pin from "not yet diverged", not carry the PRIOR attempt's revert forward as if
        it were this run's."""
        carried = InProgressDeploy(
            app_image=OLD_TAG,
            from_image=OLD_TAG,
            started_at="t0",
            phase="swap",
            sites={SITE: SiteMigration(status="done", image=OLD_TAG)},
        )
        carried.worker_image = OLD_TAG
        carried.worker_nginx_image = OLD_NGINX_TAG
        carried.worker_pin_set = True
        orch = make_orch(tmp_path, deployments=Deployments(in_progress=carried))

        orch._begin_in_progress(NEW_TAG, NEW_NGINX_TAG, OLD_TAG)

        ip = orch._in_progress()
        assert ip.worker_pin_set is False
        assert ip.worker_image is None
        assert ip.pinned_image == NEW_TAG  # falls back to this run's OWN target, not the stale revert

    def test_begin_in_progress_never_resets_a_carried_restore_db_requested(self, tmp_path):
        """Decision 2/3's proof lives on the PARK, not the run: a finish/go-back retry that
        itself requests no restore must not downgrade an earlier TRUE back to this run's own
        False, and a retry that still requests none must not "discover" a False a prior
        ambiguous (pre-fix, ``None``) record never proved."""
        carried_true = InProgressDeploy(
            app_image=NEW_TAG, from_image=OLD_TAG, started_at="t0", phase="migrate", restore_db_requested=True
        )
        orch = make_orch(tmp_path, deployments=Deployments(in_progress=carried_true))
        orch._begin_in_progress(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, restore_db_requested=False)
        assert orch._in_progress().restore_db_requested is True

        carried_unknown = InProgressDeploy(
            app_image=NEW_TAG, from_image=OLD_TAG, started_at="t0", phase="migrate", restore_db_requested=None
        )
        orch2 = make_orch(tmp_path, deployments=Deployments(in_progress=carried_unknown))
        orch2._begin_in_progress(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, restore_db_requested=False)
        assert orch2._in_progress().restore_db_requested is None

    def test_begin_in_progress_proves_false_on_a_fresh_park_that_never_requests_restore(self, tmp_path):
        """A brand-new park (no carried record) written by current code always records an
        explicit answer -- never leaves `restore_db_requested` as the ambiguous `None` an
        older fmx's park would."""
        orch = make_orch(tmp_path, deployments=None)
        orch._begin_in_progress(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, restore_db_requested=False)
        assert orch._in_progress().restore_db_requested is False

    def test_a_finish_run_reuses_the_carried_dumps_instead_of_a_fresh_one(self, rig, tmp_path):
        """The dumps under the carried ``backup_dir`` are the pre-migrate state; a fresh
        ``_backup_all`` now would instead capture whatever this run's already-migrated sites
        look like, losing the one copy a rollback could still use."""
        backup_dir = tmp_path / "backups" / "deploy-old"
        backup_dir.mkdir(parents=True)
        original_dump = backup_dir / "db-shopdb.sql"
        original_dump.write_text("ORIGINAL DUMP")
        carried = InProgressDeploy(
            app_image=NEW_TAG,
            from_image=OLD_TAG,
            started_at="t0",
            phase="migrate",
            sites={SITE: SiteMigration(status="done", image=NEW_TAG)},
            backup_dir=str(backup_dir),
        )
        r = rig(deployments=Deployments(in_progress=carried))
        r.orch._db_manager = MagicMock(return_value=(MagicMock(), "shopdb"))

        r.orch.deploy(NEW_TAG)

        r.orch._backup_all.assert_not_called()
        r.orch._record.assert_called_once_with(
            NEW_TAG, "migrated", nginx_image=NEW_NGINX_TAG, backups={SITE: original_dump}
        )

    def test_a_declined_restore_db_during_going_back_still_parks(self, rig, tmp_path):
        """``--previous --restore-db`` imports a dump per site before migrate/swap; a site
        restored counts as a schema move for parking purposes, so a decline partway through the
        set (here: the second site) must park rather than silently unwind a bench whose first
        site's database already changed."""
        r = rig(
            switch=SwitchConfig(migrate=False),
            site_names=[SITE, SITE2],
            _restore_db={"side_effect": [None, RestoreNotConfirmed("not typed")]},
        )
        dumps = {SITE: tmp_path / "d1.sql", SITE2: tmp_path / "d2.sql"}

        with pytest.raises(DeployError, match="parked"):
            r.orch.deploy(NEW_TAG, migrate_override=False, restore_db_dumps=dumps)

        ip = r.orch.config.deployments.in_progress
        assert ip is not None
        assert ip.sites[SITE].status == "done"
        assert ip.sites[SITE2].status == "started"
        # Recorded before the loop touched either site, from the dumps' own shared directory --
        # NOT `backup_dir`, which this run never even takes (no insurance dump with migrate off).
        assert ip.restore_db_dir == str(tmp_path)
        # Decision 1: this park's life DID attempt --restore-db, proven explicitly so a later
        # resume reads `restore_db_dir`, never guesses `backup_dir` is the operator's dump.
        assert ip.restore_db_requested is True

    def test_a_go_back_run_keeps_the_original_backup_dir_after_its_own_backup_fails(self, rig, tmp_path):
        """A go-back run (target is `from_image`) still takes its own insurance dump, but that
        dump is of the HALF-MIGRATED schema -- it must not overwrite `in_progress.backup_dir`.
        A second failure here (restore_db blows up after the fresh backup) must leave the
        recorded dir, and the parked report, still naming the ORIGINAL pre-migrate dumps."""
        carried = InProgressDeploy(
            app_image=NEW_TAG,
            from_image=OLD_TAG,
            started_at="t0",
            phase="migrate",
            sites={SITE: SiteMigration(status="done", image=NEW_TAG)},
            backup_dir="/b/deploy-old",
        )
        r = rig(
            deployments=Deployments(in_progress=carried),
            _restore_db={"side_effect": RuntimeError("boom")},
        )

        with pytest.raises(DeployError) as exc:
            r.orch.deploy(OLD_TAG, migrate_override=False, restore_db_dumps={SITE: tmp_path / "old.sql"})

        assert "Backups from before the migration: /b/deploy-old/" in str(exc.value)
        r.orch._backup_all.assert_called_once()
        ip = r.orch.config.deployments.in_progress
        assert ip is not None
        assert ip.backup_dir == "/b/deploy-old"
        # The operator's requested dump is recorded separately from the insurance `backup_dir`
        # above, and from its OWN directory -- proving the two never collide.
        assert ip.restore_db_dir == str(tmp_path)

    def test_finishing_a_park_with_migrate_off_still_clears_its_recorded_maintenance(self, rig):
        """Finishing with `--no-migrate` makes THIS run's own `maintenance` flag False, but the
        ORIGINAL park may have put the page up -- clearing must still happen, or the park's 503
        is orphaned with no record left to explain it (should-fix 6)."""
        carried = InProgressDeploy(
            app_image=NEW_TAG,
            from_image=OLD_TAG,
            started_at="t0",
            phase="migrate",
            sites={SITE: SiteMigration(status="done", image=NEW_TAG)},
            maintenance_recorded=True,
            maintenance_mode_already_on=False,
        )
        r = rig(deployments=Deployments(in_progress=carried), switch=SwitchConfig(migrate=False))

        r.orch.deploy(NEW_TAG, migrate_override=False)

        assert [a[0] for a, _k in r.calls("set_maintenance_mode")] == [0]


class TestHealthGateParkRecovery:
    """A park recorded at `phase="health"` means the live containers right now are the ones
    THIS SAME park's own health gate already found unresponsive: `set_maintenance_mode`'s HTTP
    confirm can never pass against them, and the documented way out
    (`fmx switch --previous --restore-db --yes`, or a plain finish) must not be blocked by a
    confirm checking a container already known dead. Every other park shape -- stopped before
    its own health gate ever ran, or no park at all -- still requires the confirm exactly as
    before."""

    def _dead_health_gate_park(self, target):
        return Deployments(
            in_progress=InProgressDeploy(
                app_image=target,
                from_image=OLD_TAG,
                started_at="t0",
                phase="health",
                sites={SITE: SiteMigration(status="done", image=target)},
            )
        )

    def test_going_back_from_a_dead_health_gate_park_skips_the_confirm(self, rig):
        r = rig(deployments=self._dead_health_gate_park(NEW_TAG))
        r.orch.deploy(OLD_TAG)
        enable_calls = [(a, k) for a, k in r.calls("set_maintenance_mode") if a[0] == 1]
        assert enable_calls
        assert enable_calls[0][1]["enable_confirm_required"] is False

    def test_finishing_a_dead_health_gate_park_also_skips_the_confirm(self, rig):
        r = rig(deployments=self._dead_health_gate_park(NEW_TAG))
        r.orch.deploy(NEW_TAG)
        enable_calls = [(a, k) for a, k in r.calls("set_maintenance_mode") if a[0] == 1]
        assert enable_calls
        assert enable_calls[0][1]["enable_confirm_required"] is False

    def test_a_park_stopped_before_its_own_health_gate_still_requires_the_confirm(self, rig):
        """`phase="migrate"` means the switch parked before it ever reached its health gate --
        the live containers are still the OLD ones, which this park never found broken -- so a
        retry must not relax a confirm it never actually failed."""
        carried = InProgressDeploy(
            app_image=NEW_TAG,
            from_image=OLD_TAG,
            started_at="t0",
            phase="migrate",
            sites={SITE: SiteMigration(status="done", image=NEW_TAG)},
        )
        r = rig(deployments=Deployments(in_progress=carried))
        r.orch.deploy(NEW_TAG)
        enable_calls = [(a, k) for a, k in r.calls("set_maintenance_mode") if a[0] == 1]
        assert enable_calls
        assert enable_calls[0][1].get("enable_confirm_required", True) is True

    def test_a_normal_switch_with_no_park_still_requires_the_confirm(self, rig):
        r = rig(deployments=_current_state(OLD_TAG))
        r.orch.deploy(NEW_TAG)
        enable_calls = [(a, k) for a, k in r.calls("set_maintenance_mode") if a[0] == 1]
        assert enable_calls
        assert enable_calls[0][1].get("enable_confirm_required", True) is True


class TestWorkerPinOrdering:
    """`_pin_workers` must write `in_progress.worker_image` BEFORE deriving and writing the
    file -- that ordering is the fix this ticket makes: a kill between the two must find the
    record already naming what the file either already shows or will show on the next re-pin."""

    def test_the_record_already_names_the_target_when_the_file_write_runs(self, tmp_path, monkeypatch):
        ip = InProgressDeploy(app_image=OLD_TAG, started_at="t0", phase="prepare")
        orch = make_orch(tmp_path, deployments=Deployments(in_progress=ip))
        seen = {}

        def _spy_write(workers):
            # Read the SAME `in_progress` object `_pin_workers` is about to derive from, at the
            # moment the file write would happen -- proving the record update already landed.
            # `workers` is a bare MagicMock here (`make_bench`), so read straight off `orch`.
            seen["worker_image"] = ip.worker_image
            seen["worker_pin_set"] = ip.worker_pin_set
            return []

        monkeypatch.setattr(
            "frappe_manager.site_manager.modules.deploy_orchestrator.pin_workers_to_current_deployment",
            _spy_write,
        )

        orch._pin_workers(NEW_TAG, NEW_NGINX_TAG)

        assert seen == {"worker_image": NEW_TAG, "worker_pin_set": True}


class TestDismissUnfinishedSwitch:
    def _parked(self, tmp_path, running):
        ip = InProgressDeploy(app_image=NEW_TAG, from_image=OLD_TAG, started_at="t0", phase="migrate")
        orch = make_orch(tmp_path, deployments=Deployments(in_progress=ip))
        orch._frappe_running = MagicMock(return_value=running)
        orch._unwind_maintenance = MagicMock()
        orch._clear_in_progress = MagicMock()
        return orch

    def test_dismiss_on_a_running_bench_unwinds_and_clears(self, tmp_path):
        orch = self._parked(tmp_path, running=True)
        orch.dismiss_unfinished_switch()
        orch._unwind_maintenance.assert_called_once()
        orch._clear_in_progress.assert_called_once()

    def test_dismiss_on_a_stopped_bench_refuses_and_changes_nothing(self, tmp_path):
        """``_unwind_maintenance`` silently skips the Frappe maintenance_mode clear when nothing
        is running, and `resume_workers` only warns -- dismissing anyway would claim "maintenance
        off, jobs resumed" and clear the record while the site still serves 503 with no parked
        warning left to explain why."""
        orch = self._parked(tmp_path, running=False)

        with pytest.raises(DeployError) as exc:
            orch.dismiss_unfinished_switch()

        assert str(exc.value) == (
            "mybench is stopped; start it first ('fmx start mybench'), then run 'fmx switch mybench --dismiss'."
        )
        orch._unwind_maintenance.assert_not_called()
        orch._clear_in_progress.assert_not_called()
        assert orch.config.deployments.in_progress is not None


class TestRecordBookkeeping:
    def test_record_rotates_current_into_previous_and_appends_history(self, tmp_path):
        state = Deployments(
            current=Deployment(app_image=OLD_TAG, deployed_at="t0", migrate_status="migrated"),
            history=[
                Deployment(app_image=OLD_TAG, deployed_at="t0", migrate_status="migrated"),
            ],
        )
        orch = make_orch(tmp_path, deployments=state)
        orch._record(NEW_TAG, "migrated", NEW_NGINX_TAG, backups={SITE: Path("/b/db.sql")})
        result = orch.config.deployments
        assert result.previous.app_image == OLD_TAG
        assert result.current.app_image == NEW_TAG
        assert result.current.nginx_image == NEW_NGINX_TAG
        assert [e.app_image for e in result.history] == [OLD_TAG, NEW_TAG]
        assert result.history[-1].backups == {SITE: "/b/db.sql"}
        assert result.history[-1].migrate_status == "migrated"
        assert result.last_at == result.history[-1].deployed_at
        # The SAME record for both `current` and the appended history row, not a copy.
        assert result.current is result.history[-1]
        orch.config.export_to_toml.assert_called_once_with(Path(orch.config.root_path))

    def test_record_on_a_virgin_bench_creates_the_state(self, tmp_path):
        orch = make_orch(tmp_path, deployments=None)
        orch._record(NEW_TAG, "skipped", NEW_NGINX_TAG)
        result = orch.config.deployments
        assert result.previous is None
        assert result.current.app_image == NEW_TAG
        assert result.history[-1].backups == {}

    def test_re_recording_the_current_image_keeps_the_older_previous(self, tmp_path):
        """``previous`` must not collapse onto ``current``.

        The health-gate rollback records the image that is ALREADY current (it re-pinned the running
        old image). Rotating it into ``previous`` would make the operator's next escape hatch,
        ``fm switch --previous``, a redeploy of what is already live and strand the genuinely older
        release.
        """
        older = "reg.example/shop:v0"
        state = Deployments(
            current=Deployment(app_image=OLD_TAG, deployed_at="t0", migrate_status="migrated"),
            previous=Deployment(app_image=older, deployed_at="t-1", migrate_status="migrated"),
            history=[Deployment(app_image=OLD_TAG, deployed_at="t0", migrate_status="migrated")],
        )
        orch = make_orch(tmp_path, deployments=state)
        orch._record(OLD_TAG, "rollback", OLD_NGINX_TAG)
        result = orch.config.deployments
        assert result.current.app_image == OLD_TAG
        assert result.previous.app_image == older
        assert [e.app_image for e in result.history] == [OLD_TAG, OLD_TAG]

    def test_current_deployed_image_reads_the_recorded_image(self, tmp_path):
        assert make_orch(tmp_path)._current_deployed_image() is None
        assert make_orch(tmp_path, deployments=Deployments())._current_deployed_image() is None
        state = _current_state(OLD_TAG)
        assert make_orch(tmp_path, deployments=state)._current_deployed_image() == OLD_TAG

    def test_every_sites_dump_is_recorded_not_only_the_primarys(self, tmp_path):
        """``backups`` is what a later ``fm switch --previous --restore-db`` reads back.

        Recording one entry for a bench that dumped N schemas makes that restore silently
        incomplete: it succeeds, says nothing, and leaves every unrecorded site on the data
        the release being abandoned wrote.
        """
        orch = make_orch(tmp_path, site_names=[SITE, SITE2])
        orch._record(
            NEW_TAG,
            "migrated",
            NEW_NGINX_TAG,
            backups={SITE: Path("/b/db-shopdb.sql"), SITE2: Path("/b/db-annexdb.sql")},
        )
        entry = orch.config.deployments.history[-1]
        assert entry.backups == {SITE: "/b/db-shopdb.sql", SITE2: "/b/db-annexdb.sql"}

    def test_a_two_site_deploy_records_a_dump_per_site_as_strings(self, rig):
        """End to end: the dumps ``_backup_all`` returned are the dumps history carries, and
        they are stored as ``str`` because that is what the model holds."""
        r = rig(site_names=[SITE, SITE2])
        del r.orch._record  # the real bookkeeping is what this pins
        r.orch.deploy(NEW_TAG)
        entry = r.orch.config.deployments.history[-1]
        assert entry.backups == {site: str(path) for site, path in r.backups.items()}
        assert sorted(entry.backups) == sorted([SITE, SITE2])
        assert all(isinstance(value, str) for value in entry.backups.values())


# ================================================================== rollback


class TestRollback:
    """The internal health-gate recovery: minimal by design."""

    def _rollback_rig(self, tmp_path, switch=None, deployments=None, healthy=True, site_names=None):
        orch = make_orch(tmp_path, switch=switch, deployments=deployments, site_names=site_names)
        manager = MagicMock()
        # Not manager-attached: resolving the companion is not a step of the "minimal by design"
        # transcript the ordering test below pins.
        orch._resolve_nginx_image = MagicMock(side_effect=_nginx_for)
        for name, result in (
            ("_fetch_image", {}),
            ("_pin_workers", {}),
            ("_refresh_apps_txt", {}),
            ("_restore_db", {}),
            ("_up_workers", {}),
            ("_health_check", {"return_value": healthy}),
            ("_ensure_nginx", {}),
            ("resume_workers", {}),
            ("_exec_frappe", {}),
            ("_record", {}),
            ("drain_workers", {"return_value": True}),
            ("_backup_all", {}),
            ("_run_host_hook", {}),
            ("_run_container_hook", {}),
            ("set_maintenance_mode", {}),
        ):
            spy = MagicMock(**result)
            manager.attach_mock(spy, name)
            setattr(orch, name, spy)
        for owner, attr, label in (
            (orch.docker.compose, "up", "compose_up"),
            (orch.docker_ops, "render_image_compose", "render_image_compose"),
        ):
            spy = MagicMock()
            manager.attach_mock(spy, label)
            setattr(owner, attr, spy)
        return orch, manager

    def test_rollback_repins_the_previous_image_and_recreates(self, tmp_path):
        orch, manager = self._rollback_rig(tmp_path)
        orch.rollback(OLD_TAG)
        assert [n for n, _a, _k in manager.mock_calls] == [
            "_fetch_image",
            "render_image_compose",
            "_pin_workers",
            "_refresh_apps_txt",
            "compose_up",
            "_health_check",
            "_up_workers",
            "_ensure_nginx",
            "resume_workers",
            "set_maintenance_mode",
            "_record",
        ]
        orch._refresh_apps_txt.assert_called_once_with(OLD_TAG)
        orch.docker_ops.render_image_compose.assert_called_once_with(OLD_TAG, OLD_NGINX_TAG)
        orch._pin_workers.assert_called_once_with(OLD_TAG, OLD_NGINX_TAG)
        orch._record.assert_called_once_with(OLD_TAG, "rollback", nginx_image=OLD_NGINX_TAG)

    def test_rollback_does_not_start_workers_before_the_health_gate(self, tmp_path):
        """Workers come up only once the rolled-back web tier proves itself; bringing them up
        earlier would resume job processing under a replica that might still be broken."""
        orch, manager = self._rollback_rig(tmp_path)
        orch.rollback(OLD_TAG)
        names = [n for n, _a, _k in manager.mock_calls]
        assert names.index("_health_check") < names.index("_up_workers")

    def test_rollback_never_drains_backs_up_migrates_or_hooks(self, tmp_path):
        orch, _ = self._rollback_rig(tmp_path)
        orch.rollback(OLD_TAG)
        orch.drain_workers.assert_not_called()
        orch._backup_all.assert_not_called()
        orch._run_host_hook.assert_not_called()
        orch._run_container_hook.assert_not_called()

    def test_rollback_clears_maintenance_mode_globally(self, tmp_path):
        orch, _ = self._rollback_rig(tmp_path)
        orch.rollback(OLD_TAG)
        orch.set_maintenance_mode.assert_called_once_with(0)

    def test_a_failing_maintenance_clear_only_warns(self, tmp_path):
        orch, _ = self._rollback_rig(tmp_path)
        orch.set_maintenance_mode.side_effect = docker_error("gone")
        orch.rollback(OLD_TAG)
        orch._record.assert_called_once_with(OLD_TAG, "rollback", nginx_image=OLD_NGINX_TAG)
        assert any("Could not clear maintenance mode" in str(c.args) for c in orch.output.warning.call_args_list)

    def test_rollback_imports_the_dump_before_the_swap(self, tmp_path):
        orch, manager = self._rollback_rig(tmp_path)
        dump = tmp_path / "db.sql"
        orch.rollback(OLD_TAG, restore_db_dumps={SITE: dump})
        names = [n for n, _a, _k in manager.mock_calls]
        orch._restore_db.assert_called_once_with(SITE, dump)
        assert names.index("_restore_db") < names.index("compose_up")

    def test_rollback_warns_before_importing_a_dump_that_was_not_quiesced(self, tmp_path):
        orch, _ = self._rollback_rig(tmp_path)
        dump = tmp_path / "db.sql"
        orch.rollback(OLD_TAG, restore_db_dumps={SITE: dump}, quiesced=False)
        assert any("maintenance = never" in str(c.args) for c in orch.output.warning.call_args_list)

    def test_rollback_with_no_dumps_to_restore_warns_about_nothing(self, tmp_path):
        """``quiesced=False`` with no dumps to restore (``restore_db_dumps`` empty/None) is not a
        reason to warn -- there is nothing the warning would be about."""
        orch, _ = self._rollback_rig(tmp_path)
        orch.rollback(OLD_TAG, quiesced=False)
        assert not orch.output.warning.called

    def test_a_declined_dump_import_still_rolls_the_image_back(self, tmp_path):
        orch, _ = self._rollback_rig(tmp_path)
        orch._restore_db = MagicMock(side_effect=RestoreNotConfirmed("not typed"))
        orch.rollback(OLD_TAG, restore_db_dumps={SITE: tmp_path / "db.sql"})
        orch.docker.compose.up.assert_called_once()
        orch._record.assert_called_once_with(OLD_TAG, "rollback", nginx_image=OLD_NGINX_TAG)
        assert any("not typed" in str(c.args) for c in orch.output.warning.call_args_list)

    def test_every_site_in_the_dump_set_is_restored_with_its_own_dump(self, tmp_path):
        """``restore_db_dumps`` maps SITE to a dump, and the loop owes every entry a restore.

        The health gate hands back the insurance dumps for the WHOLE bench. Restoring only the
        first of them would re-pin the old image over a bench where one schema went back and
        the others stayed on the data the failed release wrote: two points in time under one
        code base, and no second dump left to fix it with.
        """
        orch, _ = self._rollback_rig(tmp_path, site_names=[SITE, SITE2])
        dumps = {SITE: tmp_path / "shop.sql", SITE2: tmp_path / "annex.sql"}
        orch.rollback(OLD_TAG, restore_db_dumps=dumps)
        assert [c.args for c in orch._restore_db.call_args_list] == [
            (SITE, dumps[SITE]),
            (SITE2, dumps[SITE2]),
        ]

    def test_one_declined_import_neither_stops_the_next_site_nor_the_image_rollback(self, tmp_path):
        """Declining is a decision about ONE database, not about the bench's image."""
        orch, _ = self._rollback_rig(tmp_path, site_names=[SITE, SITE2])
        orch._restore_db = MagicMock(side_effect=[RestoreNotConfirmed("not typed"), None])
        dumps = {SITE: tmp_path / "shop.sql", SITE2: tmp_path / "annex.sql"}
        orch.rollback(OLD_TAG, restore_db_dumps=dumps)
        assert [c.args for c in orch._restore_db.call_args_list] == [
            (SITE, dumps[SITE]),
            (SITE2, dumps[SITE2]),
        ]
        assert any("not typed" in str(c.args) for c in orch.output.warning.call_args_list)
        orch.docker.compose.up.assert_called_once()
        orch._record.assert_called_once_with(OLD_TAG, "rollback", nginx_image=OLD_NGINX_TAG)

    def test_an_unhealthy_rollback_still_records_the_pinned_reality(self, tmp_path):
        orch, _ = self._rollback_rig(tmp_path, healthy=False)
        with pytest.raises(DeployError, match=f"Rollback to {OLD_TAG} failed health check"):
            orch.rollback(OLD_TAG)
        orch._record.assert_called_once_with(OLD_TAG, "rollback", nginx_image=OLD_NGINX_TAG)
        orch.resume_workers.assert_not_called()
        orch._ensure_nginx.assert_not_called()

    def test_an_unhealthy_rollback_leaves_the_worker_containers_down(self, tmp_path):
        """B14: workers only come up after the rolled-back web tier passes its own health
        check -- a failed gate must not resume job processing under a replica that may be broken."""
        orch, _ = self._rollback_rig(tmp_path, healthy=False)
        with pytest.raises(DeployError, match="failed health check"):
            orch.rollback(OLD_TAG)
        orch._up_workers.assert_not_called()

    def test_a_halted_rollback_says_the_site_is_503_and_how_to_end_it(self, tmp_path):
        """The raise skips the `maintenance_mode 0` below it, so the site serves 503 until someone
        clears it by hand -- on a bench whose containers may simply have been slower than the gate.
        Leaving maintenance on is the safe default; leaving it unexplained is the defect."""
        orch, _ = self._rollback_rig(tmp_path, healthy=False)

        with pytest.raises(DeployError) as excinfo:
            orch.rollback(OLD_TAG)

        assert "maintenance mode ON" in str(excinfo.value)
        assert any("maintenance_mode 0" in s for s in excinfo.value.suggestions)

    def test_rollback_refuses_a_non_image_bench(self, tmp_path):
        orch, _ = self._rollback_rig(tmp_path)
        orch.config.runtime = BenchRuntime.mount
        with pytest.raises(DeployError, match="not in image runtime"):
            orch.rollback(OLD_TAG)
        orch._fetch_image.assert_not_called()

    def test_the_health_gate_rollback_preserves_the_previous_image(self, tmp_path):
        """After the auto-rollback, ``fm switch --previous`` must still reach the older release."""
        older = "reg.example/shop:v0"
        state = Deployments(
            current=Deployment(app_image=OLD_TAG, deployed_at="t1", migrate_status="migrated"),
            previous=Deployment(app_image=older, deployed_at="t0", migrate_status="skipped"),
            history=[
                Deployment(app_image=older, deployed_at="t0", migrate_status="skipped"),
                Deployment(app_image=OLD_TAG, deployed_at="t1", migrate_status="migrated"),
            ],
        )
        orch, _ = self._rollback_rig(tmp_path, deployments=state)
        del orch._record  # the real bookkeeping is what this pins
        orch.rollback(OLD_TAG)
        result = orch.config.deployments
        assert result.current.app_image == OLD_TAG
        assert result.previous.app_image == older


class TestRollingRestart:
    def _restart_rig(self, tmp_path, deployments=None, running=True):
        orch = make_orch(tmp_path, deployments=deployments)
        orch._frappe_running = MagicMock(return_value=running)
        orch._snapshot_compose = MagicMock(return_value={"snap": b"x"})
        orch._fetch_image = MagicMock()
        orch._rolling_swap = MagicMock()
        orch._record = MagicMock()
        orch._resolve_nginx_image = MagicMock(side_effect=_nginx_for)
        current_image = deployments.current.app_image if deployments and deployments.current else None
        orch.compose.get_all_images.return_value = {"frappe": {"image": current_image}}
        return orch

    def test_rolling_restart_reuses_the_current_image_on_both_sides(self, tmp_path):
        orch = self._restart_rig(tmp_path, _current_state(OLD_TAG))
        orch.rolling_restart()
        orch._fetch_image.assert_called_once_with(OLD_TAG, OLD_NGINX_TAG)
        orch._rolling_swap.assert_called_once_with(OLD_TAG, OLD_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"snap": b"x"})

    def test_rolling_restart_refuses_an_unrecorded_bench(self, tmp_path):
        orch = self._restart_rig(tmp_path, Deployments())
        with pytest.raises(DeployError, match="No deployed image recorded"):
            orch.rolling_restart()
        orch._rolling_swap.assert_not_called()

    def test_rolling_restart_refuses_a_stopped_web_tier(self, tmp_path):
        orch = self._restart_rig(tmp_path, _current_state(OLD_TAG), running=False)
        with pytest.raises(DeployError, match="Web tier is not running"):
            orch.rolling_restart()
        orch._rolling_swap.assert_not_called()

    def test_rolling_restart_refuses_a_compose_pinned_to_a_different_image(self, tmp_path):
        """B20: a bench left mid-switch has the compose pinned to the IN-FLIGHT image while the
        record still names the old one -- --rolling must refuse rather than silently re-render
        the compose back onto the recorded (old) image, discarding the in-flight switch."""
        orch = self._restart_rig(tmp_path, _current_state(OLD_TAG))
        orch.compose.get_all_images.return_value = {"frappe": {"image": "reg.example/shop:mid-switch"}}
        with pytest.raises(DeployError, match="fmx switch") as excinfo:
            orch.rolling_restart()
        assert "fmx restart --recreate" in str(excinfo.value)
        orch._rolling_swap.assert_not_called()
        orch._fetch_image.assert_not_called()

    def test_rolling_restart_refuses_a_stuck_rolling_render(self, tmp_path):
        """A prior `--rolling` killed mid-swap leaves frappe/nginx scaled with no
        `container_name` and the SAME image still in the file -- the image-pin guard above never
        fires for it. `_rolling_swap` cannot tell its own new replica apart from the one the
        killed attempt already brought up, so this must refuse rather than retry into that dead
        end, naming the verb that actually recovers it -- `fmx restart --recreate` runs against
        the stuck compose as found and would NOT restore the shape, so it is deliberately not
        named here."""
        orch = self._restart_rig(tmp_path, _current_state(OLD_TAG))
        orch.compose.get_services_list.return_value = ["frappe", "nginx", "socketio"]
        orch.compose.yml = {"services": {"frappe": {}, "nginx": {}, "socketio": {"container_name": "shop-socketio"}}}
        with pytest.raises(DeployError, match="rolling restart of .* was interrupted") as excinfo:
            orch.rolling_restart()
        assert "fmx start" in str(excinfo.value)
        assert "restart --recreate" not in str(excinfo.value)
        orch._rolling_swap.assert_not_called()
        orch._fetch_image.assert_not_called()

    def test_rolling_restart_surfaces_a_background_tier_failure_naming_it(self, tmp_path):
        """No migrate, no image change, nothing to park or roll back to here (old and new are
        the same image) -- the fix is simply that this must no longer be silently swallowed:
        it propagates as a DeployError the CLI reports and exits non-zero on."""
        orch = self._restart_rig(tmp_path, _current_state(OLD_TAG))
        orch._rolling_swap = MagicMock(side_effect=BackgroundTierSwapError(f"socketio failed to come up on {OLD_TAG}"))
        with pytest.raises(BackgroundTierSwapError, match="socketio failed to come up"):
            orch.rolling_restart()


# ======================================== the destructive-restore confirmation


class TestRestoreConfirmation:
    """``_restore_db`` / ``_confirm_restore``: what is REFUSED."""

    def _restorer(self, tmp_path, external=True, interactive=True, answer="shopdb"):
        orch = make_orch(tmp_path)
        if external:
            orch.config.database[SITE] = SimpleNamespace(host="db.example", port=3306)
        manager = MagicMock()
        manager.database_server_info = SimpleNamespace(host="db.example", port=3306)
        manager.db_run_query.return_value = SimpleNamespace(stdout=["1\t42"])
        orch._db_manager = MagicMock(return_value=(manager, "shopdb"))
        orch.output.is_interactive.return_value = interactive
        orch.output.prompt_ask.return_value = answer
        dump = tmp_path / "dump.sql"
        dump.write_text("-- dump")
        return orch, manager, dump

    def test_a_missing_dump_is_a_warning_not_an_import(self, tmp_path):
        orch, manager, _ = self._restorer(tmp_path)
        orch._restore_db(SITE, tmp_path / "absent.sql")
        manager.db_import.assert_not_called()
        assert orch.output.warning.called

    def test_an_unresolvable_db_name_refuses_the_import(self, tmp_path):
        orch, manager, dump = self._restorer(tmp_path)
        orch._db_manager = MagicMock(return_value=(manager, None))
        orch._restore_db(SITE, dump)
        manager.db_import.assert_not_called()

    def test_the_mariadb_is_confirmed_like_any_other_schema(self, tmp_path):
        """fm owning the container is not a reason to drop its tables unasked: the
        operator loses the same site data either way, so the typed-name question is
        the same. Only the wording naming the owner differs."""
        orch, manager, dump = self._restorer(tmp_path, external=False)
        orch._restore_db(SITE, dump)
        orch.output.prompt_ask.assert_called_once()
        manager.db_run_query.assert_called_once()
        manager.db_import.assert_called_once_with("shopdb", dump, force=True)
        warned = " ".join(str(c.args) for c in orch.output.warning.call_args_list)
        assert "fmx's own mariadb container" in warned

    def test_typing_the_schema_name_authorises_the_overwrite(self, tmp_path):
        orch, manager, dump = self._restorer(tmp_path, answer=" shopdb ")
        orch._restore_db(SITE, dump)
        manager.db_import.assert_called_once_with("shopdb", dump, force=True)

    def test_a_wrong_answer_refuses_the_import_entirely(self, tmp_path):
        orch, manager, dump = self._restorer(tmp_path, answer="yes")
        with pytest.raises(RestoreNotConfirmed, match="Nothing was imported"):
            orch._restore_db(SITE, dump)
        manager.db_import.assert_not_called()

    def test_the_prompt_quotes_the_live_table_count(self, tmp_path):
        orch, _manager, dump = self._restorer(tmp_path)
        orch._restore_db(SITE, dump)
        warned = " ".join(str(c.args) for c in orch.output.warning.call_args_list)
        assert "it holds 42 tables right now" in warned

    def test_an_absent_schema_is_described_as_a_create(self, tmp_path):
        orch, manager, dump = self._restorer(tmp_path)
        manager.db_run_query.return_value = SimpleNamespace(stdout=["0\t0"])
        orch._restore_db(SITE, dump)
        warned = " ".join(str(c.args) for c in orch.output.warning.call_args_list)
        assert "does not exist on that server yet" in warned

    def test_an_unreadable_count_still_demands_the_typed_name(self, tmp_path):
        orch, manager, dump = self._restorer(tmp_path, answer="nope")
        manager.db_run_query.side_effect = RuntimeError("TLS handshake failed")
        with pytest.raises(RestoreNotConfirmed):
            orch._restore_db(SITE, dump)
        warned = " ".join(str(c.args) for c in orch.output.warning.call_args_list)
        assert "could not read how many tables" in warned

    def test_non_interactive_imports_unconfirmed_without_querying(self, tmp_path):
        orch, manager, dump = self._restorer(tmp_path, interactive=False)
        orch._restore_db(SITE, dump)
        orch.output.prompt_ask.assert_not_called()
        manager.db_run_query.assert_not_called()
        manager.db_import.assert_called_once_with("shopdb", dump, force=True)

    def test_a_promptless_output_mode_imports_unconfirmed(self, tmp_path):
        orch, manager, dump = self._restorer(tmp_path)
        orch.output.prompt_ask.side_effect = NonInteractiveError("json mode")
        orch._restore_db(SITE, dump)
        manager.db_import.assert_called_once_with("shopdb", dump, force=True)

    def test_an_external_import_failure_carries_the_tls_hint(self, tmp_path):
        orch, manager, dump = self._restorer(tmp_path)
        manager.db_import.side_effect = RuntimeError("access denied")
        with pytest.raises(DeployError, match=r"ca-bundle\.pem"):
            orch._restore_db(SITE, dump)

    def test_a_mariadb_import_failure_propagates_unwrapped(self, tmp_path):
        orch, manager, dump = self._restorer(tmp_path, external=False)
        manager.db_import.side_effect = RuntimeError("access denied")
        with pytest.raises(RuntimeError, match="access denied"):
            orch._restore_db(SITE, dump)


# ============================================================ new-app install


class TestInstallNewApps:
    """The baked set is read from the IMAGE, not from bench config.

    ``config.apps_list`` is filled in memory by a bake and deliberately never
    persisted, so once ``fm bake`` and ``fm switch`` became separate commands a
    config-sourced list was always empty on a switch and nothing was ever
    reconciled. Finalize now asks the new container what it carries, which means
    two probes: the ``apps/`` listing (the image) and ``bench list-apps`` (the
    site). ``apps/`` is used rather than ``sites/apps.txt`` because that file is a
    host bind in image runtime, so the image's own copy is shadowed inside the
    container.
    """

    APPS_LS = "ls -1 /workspace/frappe-bench/apps"

    def _installer(self, tmp_path, switch=None, baked=(), listed="", site_names=None):
        """``baked`` is what the image's ``apps/`` listing returns; ``listed`` is the
        ``bench list-apps`` output, either one string used for every site or a
        ``{site: output}`` mapping when the sites carry different apps."""
        orch = make_orch(tmp_path, switch=switch or SwitchConfig(), site_names=site_names)
        per_site = listed if isinstance(listed, dict) else dict.fromkeys(orch.sites, listed)

        def _exec(command, user="frappe"):
            if command == self.APPS_LS:
                return SimpleNamespace(stdout=list(baked))
            site = command.split("--site ", 1)[1].split()[0]
            return SimpleNamespace(stdout=per_site[site].splitlines())

        orch._exec_frappe = MagicMock(side_effect=_exec)
        return orch

    def _installed(self, orch):
        return [c.args[0] for c in orch._exec_frappe.call_args_list if "install-app" in c.args[0]]

    def _installs(self, orch):
        """``(site, app)`` per issued ``bench --site <site> install-app <app>``."""
        return [(c.split("--site ", 1)[1].split()[0], c.split()[-1]) for c in self._installed(orch)]

    def test_install_apps_disabled_reconciles_nothing(self, tmp_path):
        orch = self._installer(tmp_path, SwitchConfig(install_apps=False), ("erpnext",), "frappe\n")
        orch._install_new_apps()
        orch._exec_frappe.assert_not_called()

    def test_the_image_is_asked_what_it_carries(self, tmp_path):
        orch = self._installer(tmp_path, baked=("frappe", "hrms"), listed="frappe\n")
        orch._install_new_apps()
        assert orch._exec_frappe.call_args_list[0].args[0] == self.APPS_LS

    def test_an_image_with_no_readable_apps_reconciles_nothing(self, tmp_path):
        orch = self._installer(tmp_path, baked=(), listed="frappe\n")
        orch._install_new_apps()
        assert self._installed(orch) == []

    def test_an_unreadable_site_app_list_skips_rather_than_reinstalling(self, tmp_path):
        """No 'frappe' in the output means the parse is untrustworthy."""
        orch = self._installer(tmp_path, baked=("erpnext",), listed="Traceback (most recent call last):")
        orch._install_new_apps()
        assert self._installed(orch) == []
        assert any("skipping new-app install" in str(c.args) for c in orch.output.warning.call_args_list)

    def test_only_the_missing_apps_are_installed(self, tmp_path):
        orch = self._installer(tmp_path, baked=("erpnext", "hrms", "payments"), listed="frappe\nerpnext\n")
        orch._install_new_apps()
        commands = self._installed(orch)
        assert [c.split()[-1] for c in commands] == ["hrms", "payments"]

    def test_nothing_missing_means_no_install_call(self, tmp_path):
        orch = self._installer(tmp_path, baked=("erpnext",), listed="frappe\nerpnext\n")
        orch._install_new_apps()
        assert self._installed(orch) == []

    def test_a_failed_install_aborts_finalize_loudly(self, tmp_path):
        orch = self._installer(tmp_path, baked=("hrms",), listed="frappe\n")
        orch._exec_frappe = MagicMock(
            side_effect=[
                SimpleNamespace(stdout=["hrms"]),
                SimpleNamespace(stdout=["frappe"]),
                docker_error("app not found"),
            ],
        )
        with pytest.raises(DeployError, match="Failed to install new app 'hrms'"):
            orch._install_new_apps()

    def test_each_site_gets_only_the_apps_it_is_missing(self, tmp_path):
        """Sites of one bench can carry different apps (``fm create BENCH/SITE --apps``), so the
        install set is computed against each site's OWN ``bench list-apps`` rather than once for
        the bench: a set computed from the primary would reinstall on one site what it is missing
        on the other, and skip what it actually needs. The image is still asked only once."""
        orch = self._installer(
            tmp_path,
            baked=("erpnext", "hrms"),
            listed={SITE: "frappe\nerpnext\n", SITE2: "frappe\nhrms\n"},
            site_names=[SITE, SITE2],
        )
        orch._install_new_apps()
        assert self._installs(orch) == [(SITE, "hrms"), (SITE2, "erpnext")]
        assert [c.args[0] for c in orch._exec_frappe.call_args_list].count(self.APPS_LS) == 1

    def test_one_site_with_an_unreadable_app_list_does_not_skip_the_others(self, tmp_path):
        """The untrustworthy parse is that site's problem alone."""
        orch = self._installer(
            tmp_path,
            baked=("hrms",),
            listed={SITE: "Traceback (most recent call last):", SITE2: "frappe\n"},
            site_names=[SITE, SITE2],
        )
        orch._install_new_apps()
        assert self._installs(orch) == [(SITE2, "hrms")]


class TestConfigMerges:
    def test_no_configured_keys_touches_neither_file(self, tmp_path):
        orch = make_orch(tmp_path)
        orch._apply_config_merges()
        orch.bench.set_common_bench_config.assert_not_called()
        orch.bench.set_bench_site_config.assert_not_called()

    def test_each_configured_block_is_merged_into_its_own_file(self, tmp_path):
        orch = make_orch(
            tmp_path,
            switch=SwitchConfig(common_site_config={"a": 1}, site_config={"b": 2}),
        )
        orch._apply_config_merges()
        orch.bench.set_common_bench_config.assert_called_once_with({"a": 1})
        orch.bench.set_bench_site_config.assert_called_once_with(SITE, {"b": 2})

    def test_site_config_keys_are_merged_into_every_site(self, tmp_path):
        """These keys are part of the deploy, so applying them to one site and not another would
        leave the bench running one image under two configurations. ``common_site_config`` is
        bench-wide and is still written exactly once."""
        orch = make_orch(
            tmp_path,
            switch=SwitchConfig(common_site_config={"a": 1}, site_config={"b": 2}),
            site_names=[SITE, SITE2],
        )
        orch._apply_config_merges()
        assert [c.args for c in orch.bench.set_bench_site_config.call_args_list] == [
            (SITE, {"b": 2}),
            (SITE2, {"b": 2}),
        ]
        orch.bench.set_common_bench_config.assert_called_once_with({"a": 1})


# ================================================== _reload_frappe_web readiness wait


@pytest.mark.usefixtures("no_sleep")
class TestReloadFrappeWebSupervisordReadiness:
    """A container just (re)created has not bound `/fm-sockets/frappe.sock` yet: the former
    one-shot `supervisorctl` call landed on that gap and silently no-op'd. `_reload_frappe_web`
    now polls `_wait_for_reload_supervisord_ready` first, on both the dev restart and the prod
    HUP branch."""

    _STATUS_CMD = f"supervisorctl -c {SUPERVISORD_CONF} status all"
    _DEV_RELOAD_CMD = f"supervisorctl -c {SUPERVISORD_CONF} restart {DEV_WEB_SUPERVISOR_GROUP}:{DEV_WEB_SUPERVISOR_PROGRAM}"
    _PROD_RELOAD_CMD = f"supervisorctl -c {SUPERVISORD_CONF} signal HUP {PROD_WEB_SUPERVISOR_PROGRAM}"
    _NOT_READY = docker_error("OCI runtime exec failed: no such file or directory", exit_code=4)

    def test_dev_restart_runs_once_the_socket_answers_after_n_polls(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.config.environment_type = FMBenchEnvType.dev
        orch._exec_frappe = MagicMock(side_effect=[self._NOT_READY, self._NOT_READY, None, None])

        assert orch._reload_frappe_web() is True

        calls = [c.args[0] for c in orch._exec_frappe.call_args_list]
        assert calls == [self._STATUS_CMD, self._STATUS_CMD, self._STATUS_CMD, self._DEV_RELOAD_CMD]
        orch.output.warning.assert_not_called()

    def test_a_failed_status_naming_a_real_program_counts_as_ready(self, tmp_path):
        """`status all` can exit non-zero (a program not RUNNING) against a daemon that is
        genuinely up -- told apart from "socket missing" by whether the output names a program,
        same signal `BenchSupervisor.is_supervisord_running` already uses."""
        orch = make_orch(tmp_path)
        orch.config.environment_type = FMBenchEnvType.dev
        answered = docker_error("frappe-bench-frappe-dev         FATAL     needs restart", exit_code=3)
        orch._exec_frappe = MagicMock(side_effect=[answered, None])

        assert orch._reload_frappe_web() is True
        assert [c.args[0] for c in orch._exec_frappe.call_args_list] == [self._STATUS_CMD, self._DEV_RELOAD_CMD]

    def test_gives_up_and_warns_after_the_bound_without_ever_reloading(self, tmp_path):
        """MOUNT runtime: the host already owns every file, so there is no image-runtime
        startup cost to wait out -- the short 20 * 1s bound applies."""
        orch = make_orch(tmp_path)
        orch.config.environment_type = FMBenchEnvType.dev
        orch.config.runtime = BenchRuntime.mount
        orch._exec_frappe = MagicMock(side_effect=[self._NOT_READY] * RELOAD_SUPERVISORD_READY_RETRIES)

        assert orch._reload_frappe_web() is False

        # Only the readiness poll ran -- the restart itself was never attempted once the bound
        # was hit, matching the no-op this closes (a reload that never really happened must not
        # masquerade as one that did).
        assert orch._exec_frappe.call_args_list == [call(self._STATUS_CMD)] * RELOAD_SUPERVISORD_READY_RETRIES
        bound = int(RELOAD_SUPERVISORD_READY_RETRIES * RELOAD_SUPERVISORD_READY_INTERVAL)
        warned = " ".join(str(c.args) for c in orch.output.warning.call_args_list)
        assert f"{bound}s" in warned
        assert "skipped the web process reload" in warned

    def test_image_runtime_outlasts_the_mount_bound_instead_of_skipping_the_reload(self, tmp_path):
        """The actual regression this closes: `update_uid_gid`'s group-share wiring on image
        runtime measured 20.5s under CI load (Docker/frappe/helper-function.sh) -- past the 20s
        mount-runtime bound. A socket that answers on the 25th poll must still get its reload,
        not get silently skipped the way a fixed 20 * 1s bound would."""
        orch = make_orch(tmp_path)
        orch.config.environment_type = FMBenchEnvType.dev
        orch.config.runtime = BenchRuntime.image
        polls_past_mount_bound = RELOAD_SUPERVISORD_READY_RETRIES + 5
        orch._exec_frappe = MagicMock(side_effect=[self._NOT_READY] * polls_past_mount_bound + [None, None])

        assert orch._reload_frappe_web() is True

        calls = [c.args[0] for c in orch._exec_frappe.call_args_list]
        assert calls == [self._STATUS_CMD] * (polls_past_mount_bound + 1) + [self._DEV_RELOAD_CMD]
        orch.output.warning.assert_not_called()

    def test_image_runtime_gives_up_after_its_own_longer_bound(self, tmp_path):
        """Image runtime's own bound is `RELOAD_SUPERVISORD_READY_RETRIES_IMAGE`, matching
        `BenchOrchestrator`'s 600s `supervisord_timeout` and
        `BenchSupervisor.restart_supervisor_service`'s 600s `wait_timeout` -- not the mount
        runtime's 20s."""
        orch = make_orch(tmp_path)
        orch.config.environment_type = FMBenchEnvType.dev
        orch.config.runtime = BenchRuntime.image
        orch._exec_frappe = MagicMock(side_effect=[self._NOT_READY] * RELOAD_SUPERVISORD_READY_RETRIES_IMAGE)

        assert orch._reload_frappe_web() is False

        assert (
            orch._exec_frappe.call_args_list == [call(self._STATUS_CMD)] * RELOAD_SUPERVISORD_READY_RETRIES_IMAGE
        )
        bound = int(RELOAD_SUPERVISORD_READY_RETRIES_IMAGE * RELOAD_SUPERVISORD_READY_INTERVAL)
        warned = " ".join(str(c.args) for c in orch.output.warning.call_args_list)
        assert f"{bound}s" in warned
        assert "skipped the web process reload" in warned

    def test_prod_hup_path_is_unaffected_when_already_ready(self, tmp_path):
        """The common case -- supervisord already up, which is every prod reload today -- must
        keep behaving exactly as before: one quick status check, then the graceful HUP."""
        orch = make_orch(tmp_path)
        orch.config.environment_type = FMBenchEnvType.prod
        orch._exec_frappe = MagicMock(side_effect=[None, None])

        assert orch._reload_frappe_web() is True

        assert [c.args[0] for c in orch._exec_frappe.call_args_list] == [self._STATUS_CMD, self._PROD_RELOAD_CMD]
        orch.output.warning.assert_not_called()

    def test_prod_hup_path_also_waits_out_a_just_recreated_container(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.config.environment_type = FMBenchEnvType.prod
        orch._exec_frappe = MagicMock(side_effect=[self._NOT_READY, self._NOT_READY, None, None])

        assert orch._reload_frappe_web() is True

        calls = [c.args[0] for c in orch._exec_frappe.call_args_list]
        assert calls == [self._STATUS_CMD, self._STATUS_CMD, self._STATUS_CMD, self._PROD_RELOAD_CMD]

    def test_a_reload_command_failure_after_readiness_still_warns_as_before(self, tmp_path):
        """Readiness is a separate gate from the reload command itself succeeding -- a ready
        daemon that then rejects the actual restart/HUP must still warn with the ORIGINAL
        message, not the readiness one."""
        orch = make_orch(tmp_path)
        orch.config.environment_type = FMBenchEnvType.dev
        orch._exec_frappe = MagicMock(side_effect=[None, docker_error("no such process")])

        assert orch._reload_frappe_web() is False
        warned = " ".join(str(c.args) for c in orch.output.warning.call_args_list)
        assert "Could not reload the web process" in warned


# ============================================================ the rolling swap


@pytest.fixture
def no_sleep():
    with patch("frappe_manager.site_manager.modules.deploy_orchestrator.time.sleep"):
        yield


@pytest.mark.usefixtures("no_sleep")
class TestRollingSwap:
    """Overlap swap: the OLD replica is only torn down once the NEW one is healthy."""

    def _swap(self, tmp_path, frappe_ok=True, nginx_ok=True, new_frappe="newF", new_nginx="newN", scale_error=None):
        orch = make_orch(tmp_path)
        orch.compose.get_services_list.return_value = ["frappe", "nginx", "socketio", "schedule"]
        orch.compose.get_container_names.return_value = {"frappe": "shop-frappe", "nginx": "shop-nginx"}
        olds = {"frappe": ["oldF"], "nginx": ["oldN"]}
        news = {"frappe": [new_frappe] if new_frappe else [], "nginx": [new_nginx] if new_nginx else []}
        seen = {"frappe": 0, "nginx": 0}

        def _ps(service, include_stopped=False):
            seen[service] += 1
            return olds[service] if seen[service] == 1 else olds[service] + news[service]

        orch._compose_ps_ids = MagicMock(side_effect=_ps)
        orch._container_health = MagicMock(
            side_effect=lambda cid, **_kw: {"newF": frappe_ok, "newN": nginx_ok}.get(cid, False),
        )
        # The proxy confirmation is a separate concern from container plumbing (covered by its
        # own tests below); defaulted to "already confirmed" here so the plumbing tests exercise
        # ONE thing each.
        orch._container_ip = MagicMock(return_value="10.1.0.9")
        orch._wait_for_proxy_ip = MagicMock(return_value=True)
        orch._raw_docker = MagicMock()
        # ``scale_error`` keeps the REAL ``_scale`` and fails the compose call underneath it, so the
        # test exercises how a failed ``compose --scale`` is reported and unwound.
        orch._raw_compose = MagicMock(side_effect=scale_error)
        if scale_error is None:
            orch._scale = MagicMock()
        orch._pin_workers = MagicMock()
        orch._up_workers = MagicMock()
        orch._restore_compose = MagicMock()
        return orch

    def _docker_argv(self, orch):
        """``(verb, container)`` per raw-docker call that CHANGES something, with flags (and
        the value a flag takes, e.g. ``-u frappe``) stripped out.

        `_rm` inspects before removing, because `docker rm -f` exits 0 on a container that is
        not there and the drain count would otherwise include it. That probe is not a step in
        the swap's order, so it is not recorded here.
        """
        flag_arity = {"-f": 0, "-u": 1, "-t": 1, "--signal": 1}
        calls = []
        for c in orch._raw_docker.call_args_list:
            verb, *rest = c.args
            if verb == "inspect":
                continue
            cleaned = []
            i = 0
            while i < len(rest):
                skip = flag_arity.get(rest[i])
                if skip is None:
                    cleaned.append(rest[i])
                    i += 1
                else:
                    i += 1 + skip
            calls.append((verb, cleaned[0]))
        return calls

    def test_frappe_is_scaled_before_nginx(self, tmp_path):
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        assert [c.args[0] for c in orch._scale.call_args_list] == [
            {"frappe": 2},
            {"frappe": 2, "nginx": 2},
        ]

    def test_scalable_compose_is_rendered_then_the_canonical_one(self, tmp_path):
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        assert [c.kwargs["rolling"] for c in orch.docker_ops.render_image_compose.call_args_list] == [True, False]
        assert all(c.args[0] == NEW_TAG for c in orch.docker_ops.render_image_compose.call_args_list)

    def test_new_nginx_replica_is_confirmed_by_the_front_proxy_before_anything_old_is_touched(self, tmp_path):
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        orch._wait_for_proxy_ip.assert_any_call("10.1.0.9", present=True)

    def test_new_replica_never_reaching_the_proxy_aborts_and_restores_old(self, tmp_path):
        """B15: this used to raise with NO cleanup at all, stranding both web tiers up on a
        rolling-rendered compose with no container_name. OLD is still serving at this point,
        so it must unwind exactly like an unhealthy new replica: new torn down, compose
        restored, workers re-pinned to OLD."""
        orch = self._swap(tmp_path)
        orch._wait_for_proxy_ip = MagicMock(return_value=False)
        with pytest.raises(DeployError, match="front proxy never listed the new nginx replica"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        argv = self._docker_argv(orch)
        assert ("stop", "newF") in argv
        assert ("stop", "newN") in argv
        orch._restore_compose.assert_called_once_with({"p": b"old"})
        assert orch._pin_workers.call_args_list[-1].args == (OLD_TAG, OLD_NGINX_TAG)
        assert any("before old left" in str(c.args) for c in orch.output.warning.call_args_list)

    def test_old_nginx_is_stopped_then_removed_once_the_proxy_drops_it(self, tmp_path):
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        assert self._docker_argv(orch) == [
            ("exec", "fm_nginx-proxy"),  # proxy settle 1/2: new is reachable before old is touched
            ("exec", "fm_nginx-proxy"),  # proxy settle 2/2
            ("stop", "oldN"),  # the entrypoint's SIGTERM trap quits gracefully while still on
            ("exec", "fm_nginx-proxy"),  # proxy settle 1/2: marks the now-stopped oldN down in
            ("exec", "fm_nginx-proxy"),  # proxy settle 2/2: every worker before it is removed
            ("rm", "oldN"),
            ("exec", "oldF"),  # drain: fuser closes port 80 while oldF stays on the network
            ("exec", "newN"),  # settle probe 1/2: round-robins app-nginx onto BOTH replicas,
            ("exec", "newN"),  # settle probe 2/2: so the now-refusing oldF gets marked down
            ("stop", "oldF"),
            ("rm", "oldF"),
            ("exec", "newN"),  # reload: drops the now-removed frappe's IP for good
            ("rename", "newF"),
            ("rename", "newN"),
        ]

    def test_old_frappe_is_stopped_with_an_explicit_sigkill_not_a_plain_sigterm(self, tmp_path):
        """A plain `docker stop` on the OLD replica forwards SIGTERM through its own entrypoint,
        giving supervisord's graceful exit time to run its `cleanup()` -- which unconditionally
        unlinks whatever is CURRENTLY at its configured socket path. The NEW replica's entrypoint
        has already rebound that same shared `/fm-sockets/frappe.sock` by this point (last writer
        wins), so that unlink destroys the SURVIVING replica's live socket, not this one's --
        confirmed live: every `supervisorctl` against the renamed-canonical container then reports
        "no such file" until its own next restart. `docker stop --signal SIGKILL` is required
        instead, not plain `docker kill`: a killed container is NOT tracked as a manual stop, so
        its restart policy would revive it immediately (`_retire_old_nginx`'s own docstring warns
        of exactly that for a replica that exits any way other than through `docker stop`)."""
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        stop_calls = [c.args for c in orch._raw_docker.call_args_list if c.args[:1] == ("stop",)]
        assert ("stop", "--signal", "SIGKILL", "oldF") in stop_calls
        assert not any(c[-1] == "oldF" and c != ("stop", "--signal", "SIGKILL", "oldF") for c in stop_calls)

    def test_a_prompt_proxy_drop_prints_no_warning(self, tmp_path):
        """The rig's default `_wait_for_proxy_ip` confirms the drop immediately -- the common
        case -- so nothing about the late-drop warning should fire."""
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        assert not any("still lists the old nginx replica" in str(c.args) for c in orch.output.warning.call_args_list)

    def test_old_nginx_is_retired_via_a_single_docker_stop_with_the_grace(self, tmp_path):
        """`_retire_old_nginx` is nothing but `docker stop -t NGINX_QUIT_GRACE`: the entrypoint's
        own SIGTERM trap performs the graceful quit, so there is no separate exec'd quit to poll
        around and no second escalating `docker stop` -- issuing one undid itself by exiting the
        replica on its own, which the restart policy read as a crash and immediately revived."""
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        stop_calls = [c.args for c in orch._raw_docker.call_args_list if c.args[:1] == ("stop",)]
        assert ("stop", "-t", str(int(NGINX_QUIT_GRACE)), "oldN") in stop_calls
        assert not any(c.args[:2] == ("exec", "oldN") for c in orch._raw_docker.call_args_list)
        orch._wait_for_proxy_ip.assert_any_call("10.1.0.9", present=False, deadline=PROXY_DROP_DEADLINE)

    def test_old_nginx_still_running_after_the_stop_is_a_hard_failure(self, tmp_path):
        """A replica `docker stop` could not actually bring down (its own SIGKILL fired and it
        is STILL up, or the stop call itself failed) must hard-fail immediately -- the
        proxy-drop wait never runs against a container that may still be serving."""
        orch = self._swap(tmp_path)
        orch._nginx_still_running = MagicMock(return_value=True)
        with pytest.raises(DeployError, match="is still running after being stopped"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        stop_calls = [c.args for c in orch._raw_docker.call_args_list if c.args[:1] == ("stop",)]
        assert ("stop", "-t", str(int(NGINX_QUIT_GRACE)), "oldN") in stop_calls
        assert not any(c.kwargs.get("present") is False for c in orch._wait_for_proxy_ip.call_args_list)

    def test_finish_rolling_after_old_retired_also_stops_old_nginx_via_the_same_helper(self, tmp_path):
        """`_finish_rolling_after_old_retired` retires its own old replicas through the same
        `_retire_old_nginx` helper as the normal retiring loop, not a separate code path.
        Triggered here by a plain failure reading the old replica's own IP right as retirement
        begins -- a Ctrl-C or any other BaseException at that point lands the same way, since old
        cannot resume once told to retire."""
        orch = self._swap(tmp_path)
        orch._container_ip = MagicMock(side_effect=["10.1.0.9", RuntimeError("died before retiring")])
        with pytest.raises(RuntimeError, match="died before retiring"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        stop_calls = [c.args for c in orch._raw_docker.call_args_list if c.args[:1] == ("stop",)]
        assert ("stop", "-t", str(int(NGINX_QUIT_GRACE)), "oldN") in stop_calls
        assert ("rm", "oldN") in self._docker_argv(orch)

    def test_frappe_drain_closes_port_80_directly_not_via_supervisorctl(self, tmp_path):
        """`supervisorctl` shares one `/fm-sockets/frappe.sock` control socket across replicas
        of the SAME scaled service (last-writer-wins to whichever started last), so a
        `supervisorctl stop` aimed at the OLD container id would be delivered to the NEW
        replica's supervisord once it has started. `fuser` acts on port 80 inside the OLD
        container's own network namespace instead, which is never shared."""
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        drain_calls = [c.args for c in orch._raw_docker.call_args_list if c.args[:2] == ("exec", "-u")]
        assert ("exec", "-u", "frappe", "oldF", "fuser", "-k", "-TERM", "80/tcp") in drain_calls
        assert not any("supervisorctl" in str(c) for c in orch._raw_docker.call_args_list)

    def test_settling_the_frappe_upstream_cycles_once_per_replica(self, tmp_path):
        """One old + one new replica is a 2-member upstream; app-nginx's round-robin only
        guarantees visiting every member once per FULL cycle, so the settle step must send at
        least that many requests, not a fixed count."""
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        settle_calls = [
            c.args
            for c in orch._raw_docker.call_args_list
            if c.args[:2] == ("exec", "newN") and "curl" in str(c.args)
        ]
        assert len(settle_calls) == 2

    def test_settling_the_proxy_upstream_cycles_once_per_replica_on_both_sides(self, tmp_path):
        """The front proxy is a stock image with no fm template to add a shared `zone` to, so
        its passive health state is per worker: confirming an IP present or absent in its
        rendered config proves docker-gen wrote that file, not that every worker reloaded onto
        it. One old + one new nginx replica is a 2-member group either way, so settling it
        takes at least 2 requests -- once right after the new replica is confirmed present
        (proving it is reachable, not merely named, while old is still a safe fallback), and
        again right after the old one is confirmed absent but before it is torn down (marking
        it down in every worker while it can still only be refused, not silently gone)."""
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        settle_calls = [
            c.args
            for c in orch._raw_docker.call_args_list
            if c.args[:2] == ("exec", "fm_nginx-proxy") and "curl" in str(c.args)
        ]
        assert len(settle_calls) == 4

    def test_settling_the_proxy_upstream_bounds_each_curl_exec(self, tmp_path):
        """`curl --max-time 5` only bounds curl itself, once it starts running inside the
        container -- it does nothing for the `docker exec` dispatching it, which blocks
        indefinitely against a paused/wedged `fm_nginx-proxy` the same way an unbounded
        `wait-for-it` exec did (bench_site.py). Each settle call must carry its own kill
        timeout, not rely on curl's internal one."""
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        settle_calls = [
            c
            for c in orch._raw_docker.call_args_list
            if c.args[:2] == ("exec", "fm_nginx-proxy") and "curl" in str(c.args)
        ]
        assert len(settle_calls) == 4
        assert all(c.kwargs.get("timeout") == EXEC_PROBE_TIMEOUT_SECONDS for c in settle_calls)

    def test_a_hung_proxy_settle_exec_fails_within_the_bounded_timeout(self, tmp_path, monkeypatch):
        """Stand-in for `docker exec`ing a paused `fm_nginx-proxy`: the fake sleeps for
        whatever `timeout` reaches the underlying subprocess call, or 10s if none does at all
        (what happened before this fix -- measured hanging ~11 minutes on CI). A regression
        that drops the forwarded timeout makes this test run for seconds instead of finishing
        well under the 1s asserted below."""
        import frappe_manager.site_manager.modules.deploy_orchestrator as deploy_orchestrator_module

        monkeypatch.setattr(deploy_orchestrator_module, "EXEC_PROBE_TIMEOUT_SECONDS", 0.05)
        orch = make_orch(tmp_path)

        def fake_run_command_with_exit_code(full_cmd, *, timeout=None, **kwargs):
            time.sleep(timeout if timeout is not None else 10.0)
            raise DockerException(full_cmd, SubprocessOutput([], [], [], -9))

        monkeypatch.setattr(deploy_orchestrator_module, "run_command_with_exit_code", fake_run_command_with_exit_code)

        start = time.monotonic()
        orch._settle_proxy_upstream(cycle=1)
        elapsed = time.monotonic() - start

        assert elapsed < 1.0

    def test_a_late_proxy_drop_warns_and_the_swap_still_completes(self, tmp_path):
        """Measured clean under load (148,033 requests, 0 failures): once `_retire_old_nginx`
        has actually stopped the old replica, a stale rendered IP is just the proxy being slow
        to notice -- nginx's own retry already covers it, so this warns and keeps going
        instead of parking a bench that is already serving fine on the new image."""
        orch = self._swap(tmp_path)
        orch._wait_for_proxy_ip = MagicMock(side_effect=lambda ip, present, deadline=None: present)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        assert any(
            "still lists the old nginx replica" in str(c.args) and "continuing" in str(c.args)
            for c in orch.output.warning.call_args_list
        )
        assert ("rm", "oldN") in self._docker_argv(orch)
        renames = [c.args for c in orch._raw_docker.call_args_list if c.args[0] == "rename"]
        assert renames == [("rename", "newF", "shop-frappe"), ("rename", "newN", "shop-nginx")]
        assert orch.docker_ops.render_image_compose.call_args_list[-1].kwargs["rolling"] is False
        assert orch.docker_ops.render_image_compose.call_args_list[-1].args[0] == NEW_TAG
        orch._restore_compose.assert_not_called()

    def test_finishing_forward_records_the_new_image_as_current(self, tmp_path):
        """Should-fix 5: landing forward onto the new image must update
        deployments.current to match it -- otherwise the next bring-up re-pins the workers
        to the OLD image while web already runs the new one. Triggered here by the canonical
        re-render failing right after old left, the same BaseException-at-any-point-past-
        retirement the forward unwind exists for."""
        orch = self._swap(tmp_path)
        orch.docker_ops.render_image_compose = MagicMock(side_effect=[None, RuntimeError("render failed"), None])
        with pytest.raises(RuntimeError, match="render failed"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        assert orch.config.deployments.current.app_image == NEW_TAG
        assert orch.config.deployments.current.nginx_image == NEW_NGINX_TAG

    def test_an_old_already_retired_failure_warns_it_is_keeping_the_new_image(self, tmp_path):
        """The other half of S8's clean-exit pair: once old has already been told to retire it
        cannot resume, so a late failure must say it landed FORWARD, not that it kept the old
        one -- the operator-facing text, not just the record, has to tell the two outcomes
        apart."""
        orch = self._swap(tmp_path)
        orch.docker_ops.render_image_compose = MagicMock(side_effect=[None, RuntimeError("render failed"), None])
        with pytest.raises(RuntimeError, match="render failed"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        warnings = " ".join(str(c.args) for c in orch.output.warning.call_args_list)
        assert f"Rolling: swap failed after old left; keeping new, bench is now on {NEW_TAG}" in warnings

    def test_a_schema_moved_finish_forward_does_not_overwrite_the_park(self, tmp_path):
        """When a migrate already moved a site's schema, parking's own contract keeps
        deployments.current naming the OLD image while in_progress names the target;
        _record would overwrite both and must not run in this case."""
        orch = self._swap(tmp_path)
        orch.config.deployments = Deployments(
            current=Deployment(app_image=OLD_TAG, deployed_at="t0", migrate_status="migrated"),
            in_progress=InProgressDeploy(
                app_image=NEW_TAG,
                from_image=OLD_TAG,
                started_at="t0",
                phase="migrate",
                sites={SITE: SiteMigration(status="done", image=NEW_TAG)},
            ),
        )
        orch.docker_ops.render_image_compose = MagicMock(side_effect=[None, RuntimeError("render failed"), None])
        with pytest.raises(RuntimeError, match="render failed"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        assert orch.config.deployments.current.app_image == OLD_TAG
        assert orch.config.deployments.in_progress is not None

    def test_a_ctrl_c_before_old_starts_retiring_aborts_and_restores_old(self, tmp_path):
        """Ctrl-C is a BaseException like any other failure point here: before OLD starts
        retiring it is still fully alive, so the interrupt unwinds exactly like a timeout --
        new torn down, compose restored -- and the interrupt itself still propagates."""
        orch = self._swap(tmp_path)
        orch._wait_for_proxy_ip = MagicMock(side_effect=KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        argv = self._docker_argv(orch)
        assert ("stop", "newF") in argv
        assert ("stop", "newN") in argv
        orch._restore_compose.assert_called_once_with({"p": b"old"})
        assert orch._pin_workers.call_args_list[-1].args == (OLD_TAG, OLD_NGINX_TAG)

    def test_a_ctrl_c_once_old_nginx_starts_retiring_keeps_new_as_the_normal_bench(self, tmp_path):
        """Same BaseException reasoning, the other side of the line: old nginx has already
        been told to retire (cannot resume), so the SAME interrupt must land forward instead --
        new survives, renamed to canonical, non-rolling compose for the new image."""
        orch = self._swap(tmp_path)
        orch._retire_old_nginx = MagicMock(side_effect=[KeyboardInterrupt(), None])
        with pytest.raises(KeyboardInterrupt):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        renames = [c.args for c in orch._raw_docker.call_args_list if c.args[0] == "rename"]
        assert renames == [("rename", "newF", "shop-frappe"), ("rename", "newN", "shop-nginx")]
        assert orch.docker_ops.render_image_compose.call_args_list[-1].kwargs["rolling"] is False
        orch._restore_compose.assert_not_called()
        assert orch._pin_workers.call_args_list[-1].args == (NEW_TAG, NEW_NGINX_TAG)

    def test_survivors_are_renamed_back_to_the_canonical_names(self, tmp_path):
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        renames = [c.args for c in orch._raw_docker.call_args_list if c.args[0] == "rename"]
        assert renames == [("rename", "newF", "shop-frappe"), ("rename", "newN", "shop-nginx")]

    def test_a_container_that_is_not_there_is_not_counted_as_drained(self, tmp_path):
        """`docker rm -f` exits 0 for a name that does not exist, so a stale replica id would
        otherwise be counted as a replica this deploy removed."""
        orch = make_orch(tmp_path)
        orch.logger = MagicMock()

        def _absent(*args):
            if args[0] == "inspect":
                raise DockerException("docker inspect", SubprocessOutput([], [], [], 1))
            return SubprocessOutput([], [], [], 0)

        orch._raw_docker = MagicMock(side_effect=_absent)

        assert orch._rm("gone") is False
        assert [c.args[0] for c in orch._raw_docker.call_args_list] == ["inspect"]

    def test_the_non_web_tiers_follow_the_swap(self, tmp_path):
        orch = self._swap(tmp_path)
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        ups = [c.args for c in orch._raw_compose.call_args_list if c.args[0] != "rm"]
        assert ups == [
            ("up", "-d", "--pull", "never", "socketio"),
            ("up", "-d", "--pull", "never", "schedule"),
        ]
        orch._up_workers.assert_called_once()

    def test_a_failed_socketio_bring_up_raises_naming_it_and_skips_schedule(self, tmp_path):
        """Measured on alok: a combined `up socketio schedule` left BOTH containers absent
        after only socketio's name conflicted -- one call per service instead, so a conflict
        on one cannot also corrupt the other's recreate, and stopping at the first failure
        means a bad socketio never tries to rope schedule into its own abort."""
        orch = self._swap(tmp_path)
        orch._raw_compose = MagicMock(side_effect=[None, None, docker_error("name conflict"), None])
        with pytest.raises(BackgroundTierSwapError, match=f"socketio failed to come up on {NEW_TAG}"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        ups = [c.args for c in orch._raw_compose.call_args_list if c.args[0] == "up"]
        assert ups == [("up", "-d", "--pull", "never", "socketio")]
        orch._up_workers.assert_not_called()

    def test_a_failed_schedule_bring_up_raises_naming_it(self, tmp_path):
        orch = self._swap(tmp_path)
        orch._raw_compose = MagicMock(side_effect=[None, None, None, docker_error("boom")])
        with pytest.raises(BackgroundTierSwapError, match=f"schedule failed to come up on {NEW_TAG}"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        orch._up_workers.assert_not_called()

    def test_a_replica_that_crashed_on_start_earlier_is_cleared_and_found_again(self, tmp_path):
        """A stopped replica left by an earlier attempt is removed before scaling, or `--no-recreate`
        would start that same dead container as the new one on every retry; and the new replica
        is looked up among stopped containers too, so one that dies on start is still torn down."""
        orch = self._swap(tmp_path, frappe_ok=False)
        with pytest.raises(DeployError):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        assert call("rm", "-f", "frappe") in orch._raw_compose.call_args_list
        assert call("frappe", include_stopped=True) in orch._compose_ps_ids.call_args_list

    def test_a_failed_stopped_replica_clear_warns_but_does_not_abort(self, tmp_path):
        orch = self._swap(tmp_path)
        orch._raw_compose = MagicMock(side_effect=[docker_error("busy"), None, None, None])
        orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        assert any("Could not clear stopped frappe replicas" in str(c.args) for c in orch.output.warning.call_args_list)

    def test_an_unhealthy_new_frappe_keeps_the_old_one_serving(self, tmp_path):
        orch = self._swap(tmp_path, frappe_ok=False)
        with pytest.raises(DeployError, match="new frappe replica failed health check; kept old, no swap"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        assert ("stop", "oldF") not in self._docker_argv(orch)
        assert ("rm", "oldF") not in self._docker_argv(orch)
        orch._restore_compose.assert_called_once_with({"p": b"old"})
        assert orch._pin_workers.call_args_list[-1].args == (OLD_TAG, OLD_NGINX_TAG)

    def test_an_unhealthy_new_frappe_tears_down_only_the_new_replica(self, tmp_path):
        orch = self._swap(tmp_path, frappe_ok=False)
        with pytest.raises(DeployError):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        assert ("rm", "newF") in self._docker_argv(orch)
        assert all(c.args[0] == "rm" for c in orch._raw_compose.call_args_list)

    def test_a_missing_new_container_is_the_same_refusal_as_an_unhealthy_one(self, tmp_path):
        orch = self._swap(tmp_path, new_frappe=None)
        with pytest.raises(DeployError, match="new frappe replica failed health check"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        orch._container_health.assert_not_called()

    def test_an_unhealthy_new_nginx_aborts_after_frappe_came_up(self, tmp_path):
        orch = self._swap(tmp_path, nginx_ok=False)
        with pytest.raises(DeployError, match="new nginx replica failed health check; kept old, no swap"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {})
        argv = self._docker_argv(orch)
        assert ("rm", "newF") in argv
        assert ("rm", "newN") in argv
        assert ("stop", "oldN") not in argv

    def test_abort_without_a_previous_image_still_records_the_revert(self, tmp_path):
        """No prior deployment to fall back to, but the abort must still tell the record the
        forward pin no longer applies -- otherwise a park surviving this (schema moved) would
        leave `in_progress` still naming NEW while nothing is actually running it."""
        orch = self._swap(tmp_path, frappe_ok=False)
        with pytest.raises(DeployError):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, None, None, {})
        assert [c.args for c in orch._pin_workers.call_args_list] == [(NEW_TAG, NEW_NGINX_TAG), (None, None)]

    def test_scale_translates_a_failed_compose_into_a_deploy_error(self, tmp_path):
        """A non-zero ``compose`` exit raises DockerException from inside the wrapper -- the
        exit-code fields never come back -- so ``_scale`` must translate, or the swap's abort
        handler never sees a failure it recognises."""
        orch = make_orch(tmp_path)
        orch._raw_compose = MagicMock(side_effect=docker_error("pull access denied"))
        with pytest.raises(DeployError, match=r"compose scale \{'frappe': 2\} failed"):
            orch._scale({"frappe": 2})

    def test_a_failed_scale_aborts_the_swap_and_restores_the_canonical_compose(self, tmp_path):
        """Otherwise the compose is left in the ROLLING render (no ``container_name``): a later
        ``fm start`` creates containers under generated names, ``get_container_names()`` stops
        matching and fm reads the bench as down -- with orphan new replicas left behind."""
        orch = self._swap(tmp_path, scale_error=docker_error("no such image"))
        with pytest.raises(DeployError, match="compose scale"):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        orch._restore_compose.assert_called_once_with({"p": b"old"})
        assert orch._pin_workers.call_args_list[-1].args == (OLD_TAG, OLD_NGINX_TAG)
        assert ("stop", "oldF") not in self._docker_argv(orch)
        assert ("rm", "newF") in self._docker_argv(orch)

    def test_an_interrupt_mid_swap_tears_down_the_new_replica_and_restores_compose(self, tmp_path):
        """KeyboardInterrupt is a BaseException: `except Exception` here used to let a Ctrl-C
        while the new nginx replica was coming up (frappe's replica already healthy) skip
        `_abort_rolling` entirely, stranding BOTH web tiers up with the compose still pinned to
        the rolling (no ``container_name``) render."""
        orch = self._swap(tmp_path)
        orch._scale = MagicMock(side_effect=[None, KeyboardInterrupt()])
        with pytest.raises(KeyboardInterrupt):
            orch._rolling_swap(NEW_TAG, NEW_NGINX_TAG, OLD_TAG, OLD_NGINX_TAG, {"p": b"old"})
        assert ("stop", "newF") in self._docker_argv(orch)
        orch._restore_compose.assert_called_once_with({"p": b"old"})
        assert orch._pin_workers.call_args_list[-1].args == (OLD_TAG, OLD_NGINX_TAG)


# =============================================================== fetch image


class TestResolveNginxImage:
    """`_resolve_nginx_image`: explicit beats the label; the label needs `image` pulled first
    because it lives INSIDE the image; absent both, refuse naming --nginx-image, the bench and
    the image (see notes/image-pairing-design.md, "Where the nginx reference comes from")."""

    def test_an_explicit_companion_short_circuits_without_touching_the_daemon(self, tmp_path):
        orch = make_orch(tmp_path)
        assert orch._resolve_nginx_image(NEW_TAG, "explicit/nginx:v9") == "explicit/nginx:v9"
        orch.docker.image_exists.assert_not_called()
        orch.docker.pull.assert_not_called()
        orch.docker.image_labels.assert_not_called()

    def test_absent_explicit_falls_back_to_the_recorded_label(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.docker.image_exists.return_value = False
        orch.docker.image_labels.return_value = {"fm.nginx.image": NEW_NGINX_TAG}
        assert orch._resolve_nginx_image(NEW_TAG, None) == NEW_NGINX_TAG

    def test_the_app_image_is_pulled_before_the_label_is_read(self, tmp_path):
        """The label lives INSIDE the image, so it cannot be read before the image is local."""
        orch = make_orch(tmp_path)
        order = []
        orch.docker.image_exists.return_value = False
        orch.docker.pull.side_effect = lambda *a, **k: order.append("pull")

        def _labels(*_a, **_k):
            order.append("label")
            return {"fm.nginx.image": NEW_NGINX_TAG}

        orch.docker.image_labels.side_effect = _labels
        orch._resolve_nginx_image(NEW_TAG, None)
        assert order == ["pull", "label"]

    def test_no_explicit_and_no_label_refuses_naming_the_flag_the_bench_and_the_image(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.docker.image_exists.return_value = True  # already present; nothing to pull
        orch.docker.image_labels.return_value = {}
        with pytest.raises(DeployError) as exc:
            orch._resolve_nginx_image(NEW_TAG, None)
        message = str(exc.value)
        assert "--nginx-image" in message
        assert orch.bench.name in message
        assert NEW_TAG in message


class TestFetchImage:
    def test_fetch_image_translates_a_transport_error_into_a_deploy_error(self, tmp_path):
        """``_fetch_image`` no longer derives the companion (it is resolved by the caller and
        handed in), so the only failure left to translate is a real pull failure -- not a
        malformed reference. Untranslated, a ``TransportError`` sails past the CLI's
        ``except DeployError`` as a traceback instead of the pull diagnosis."""
        orch = make_orch(tmp_path)
        orch.docker.image_exists.return_value = False
        orch.docker.pull.side_effect = docker_error("manifest unknown")
        with pytest.raises(DeployError, match="Could not pull local/mybench"):
            orch._fetch_image("local/mybench", "local/mybench-nginx")


# =================================================================== migrate


class TestMigrateStep:
    def _migrator(self, tmp_path, switch=None, result=None, error=None, site_names=None):
        orch = make_orch(tmp_path, switch=switch, site_names=site_names)
        orch.docker.compose.run = MagicMock(
            side_effect=error,
            return_value=result or SimpleNamespace(combined=["ok"]),
        )
        return orch

    def test_migrate_runs_a_one_shot_removed_container_with_the_default_command(self, tmp_path):
        """The default 300s ``migrate_timeout`` wraps the command in the container's own
        ``timeout``, so the full invocation is ``timeout <budget> <bench> <command>``, run
        through the image's own ``/exec-entrypoint.sh`` so its uid/gid remap still happens --
        a raw ``--entrypoint`` override used to skip that remap and force a name-based
        ``--user frappe``, which resolves to the image's baked uid 1000 regardless of the
        host's own USERID/USERGROUP."""
        orch = self._migrator(tmp_path)
        assert orch._migrate(NEW_TAG) is True
        kwargs = orch.docker.compose.run.call_args.kwargs
        assert kwargs["entrypoint"] == "/exec-entrypoint.sh"
        assert kwargs["command"] == f"timeout 300 {BENCH_BIN} --site {SITE} migrate"
        assert kwargs["workdir"] == CONTAINER_BENCH_DIR
        assert kwargs["rm"] is True
        assert "user" not in kwargs

    def test_a_configured_migrate_command_replaces_the_default(self, tmp_path):
        orch = self._migrator(
            tmp_path,
            switch=SwitchConfig(migrate_command="--site x migrate --skip-failing", migrate_timeout=0),
        )
        orch._migrate(NEW_TAG)
        kwargs = orch.docker.compose.run.call_args.kwargs
        assert kwargs["entrypoint"] == "/exec-entrypoint.sh"
        assert kwargs["command"] == f"{BENCH_BIN} --site x migrate --skip-failing"

    def test_the_configured_timeout_is_the_budget_handed_to_the_container(self, tmp_path):
        """``[switch].migrate_timeout`` was advertised (and documented) but never read: a
        migrate that wedged on a lock hung fm forever under an open maintenance window."""
        orch = self._migrator(tmp_path, switch=SwitchConfig(migrate_timeout=42))
        orch._migrate(NEW_TAG)
        kwargs = orch.docker.compose.run.call_args.kwargs
        assert kwargs["entrypoint"] == "/exec-entrypoint.sh"
        assert shlex.split(kwargs["command"])[:3] == ["timeout", "42", BENCH_BIN]

    def test_timeout_zero_disables_the_budget_and_runs_bench_directly(self, tmp_path):
        orch = self._migrator(tmp_path, switch=SwitchConfig(migrate_timeout=0))
        orch._migrate(NEW_TAG)
        kwargs = orch.docker.compose.run.call_args.kwargs
        assert kwargs["entrypoint"] == "/exec-entrypoint.sh"
        assert kwargs["command"] == f"{BENCH_BIN} --site {SITE} migrate"

    def test_a_killed_migrate_names_the_budget_that_killed_it(self, tmp_path):
        """``timeout`` reports the kill as exit 124; anything else stays a DockerException so
        the ordinary migrate-failure text (and its docker output) is untouched."""
        error = DockerException(["docker", "compose", "run"], SubprocessOutput(["waiting"], [], ["waiting"], 124))
        orch = self._migrator(tmp_path, switch=SwitchConfig(migrate_timeout=42), error=error)
        with pytest.raises(DeployError, match=r"migrate_timeout \(42s\)"):
            orch._migrate(NEW_TAG)
        assert "waiting" in orch._migrate_log_host.read_text()

    def test_an_ordinary_migrate_failure_is_not_reported_as_a_timeout(self, tmp_path):
        orch = self._migrator(tmp_path, error=docker_error("patch exploded"))
        with pytest.raises(DockerException):
            orch._migrate(NEW_TAG)

    def test_a_failed_migrate_log_write_warns_with_the_path(self, tmp_path):
        orch = self._migrator(tmp_path)
        with patch("pathlib.Path.write_text", side_effect=OSError("disk full")):
            orch._migrate(NEW_TAG)
        assert any(
            "Could not write migrate log" in str(c.args) and str(orch._migrate_log_host) in str(c.args)
            for c in orch.output.warning.call_args_list
        )

    def test_a_sigint_coded_docker_exception_normalizes_to_keyboardinterrupt(self, tmp_path):
        """The migrate container shares fmx's process group, so Ctrl-C can kill IT first: a shell
        reports a SIGINT-killed child as exit 130, same convention as `timeout`'s own 124. That
        DockerException must come out as a KeyboardInterrupt, not propagate as itself."""
        error = DockerException(["docker", "compose", "run"], SubprocessOutput(["^C"], [], ["^C"], 130))
        orch = self._migrator(tmp_path, error=error)
        with pytest.raises(KeyboardInterrupt):
            orch._migrate(NEW_TAG)
        assert orch._migrate_interrupted_site == SITE

    def test_a_bare_keyboardinterrupt_also_names_the_site(self, tmp_path):
        """fm's own thread can see the interrupt before (or instead of) the child's
        DockerException; either order must leave the same breadcrumb for `_deploy_impl`."""
        orch = self._migrator(tmp_path, error=KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            orch._migrate(NEW_TAG)
        assert orch._migrate_interrupted_site == SITE

    def test_a_custom_migrate_commands_interrupt_carries_no_site(self, tmp_path):
        """A custom ``migrate_command`` has no per-site selector, so there is no site to name."""
        error = DockerException(["docker", "compose", "run"], SubprocessOutput(["^C"], [], ["^C"], 130))
        orch = self._migrator(
            tmp_path,
            switch=SwitchConfig(migrate_command="--site x migrate", migrate_timeout=0),
            error=error,
        )
        with pytest.raises(KeyboardInterrupt):
            orch._migrate(NEW_TAG)
        assert orch._migrate_interrupted_site is None

    def test_the_migrate_log_is_persisted_and_exported_to_hook_env(self, tmp_path):
        orch = self._migrator(tmp_path, result=SimpleNamespace(combined=["line one\n", "line two"]))
        orch._migrate(NEW_TAG)
        assert orch._migrate_log_host.read_text() == f"===== {SITE} =====\nline one\nline two"
        assert orch._migrate_log_container == f"/workspace/frappe-bench/logs/{orch._migrate_log_host.name}"
        script = orch._hook_script("echo hi", NEW_TAG)
        assert f"export MIGRATE_LOG_FILE={orch._migrate_log_container}" in script

    def test_a_failed_migrate_still_persists_its_output_and_reraises(self, tmp_path):
        error = docker_error("patch exploded")
        orch = self._migrator(tmp_path, error=error)
        with pytest.raises(DockerException):
            orch._migrate(NEW_TAG)
        assert "patch exploded" in orch._migrate_log_host.read_text()

    def test_every_site_is_migrated_once_in_site_names_order(self, tmp_path):
        """N sites means N schemas, so N migrates, primary first.

        One image swap moves the code under every schema at once, so migrating the primary and
        leaving the rest is exactly "new code against an old schema" for every other site. The
        order is `site_names` order, not any order the sites happen to sort in: the reverse-order
        rollback_db restore unwinds this walk, so the walk has to be the promised one.
        """
        orch = self._migrator(tmp_path, site_names=[SITE, SITE2])
        assert orch._migrate(NEW_TAG) is True
        assert [c.kwargs["command"] for c in orch.docker.compose.run.call_args_list] == [
            f"timeout 300 {BENCH_BIN} --site {SITE} migrate",
            f"timeout 300 {BENCH_BIN} --site {SITE2} migrate",
        ]

    def test_the_migrate_loop_stops_at_the_first_failing_site(self, tmp_path):
        """The pipeline keeps the OLD image on a migrate failure and `bench migrate` is
        resumable, so re-running the switch after the fix picks up where it stopped. Marching on
        into the remaining sites would spend the whole window on schemas that are about to be
        rolled back anyway."""
        orch = self._migrator(tmp_path, site_names=[SITE, SITE2], error=docker_error("patch exploded"))
        with pytest.raises(DockerException):
            orch._migrate(NEW_TAG)
        commands = [c.kwargs["command"] for c in orch.docker.compose.run.call_args_list]
        assert commands == [f"timeout 300 {BENCH_BIN} --site {SITE} migrate"]
        assert SITE2 not in orch._migrate_log_host.read_text()

    def test_a_custom_migrate_command_runs_once_not_once_per_site(self, tmp_path):
        """It replaces the whole command INCLUDING the site selector, so fanning it out would
        run the operator's own command N times against the one site they named in it."""
        orch = self._migrator(
            tmp_path,
            switch=SwitchConfig(migrate_command="--site x migrate --skip-failing", migrate_timeout=0),
            site_names=[SITE, SITE2],
        )
        orch._migrate(NEW_TAG)
        orch.docker.compose.run.assert_called_once()
        assert orch.docker.compose.run.call_args.kwargs["command"] == f"{BENCH_BIN} --site x migrate --skip-failing"

    def test_one_log_carries_every_site_behind_its_own_separator(self, tmp_path):
        """The hook contract is a single MIGRATE_LOG_FILE, so the sites share one file and the
        separator is what makes it readable."""
        orch = self._migrator(
            tmp_path,
            site_names=[SITE, SITE2],
            result=SimpleNamespace(combined=["done"]),
        )
        orch._migrate(NEW_TAG)
        assert orch._migrate_log_host.read_text() == f"===== {SITE} =====\ndone\n===== {SITE2} =====\ndone"


# ============================================================ release pruning


class TestPruneReleases:
    @staticmethod
    def _paired(tag: str) -> str:
        """The nginx companion a fully paired record carries -- test data only, in the naming
        `fm bake` still mints one by; prune itself no longer derives anything (see notes/
        image-pairing-design.md, "The rule")."""
        name, _, version = tag.partition(":")
        return f"{name}-nginx:{version}"

    def _pruner(self, tmp_path, tags, keep_releases=7, current=None, previous=None, backups=None, nginx_images=None):
        backups = backups or {}
        nginx_images = nginx_images or {}
        history = [
            Deployment(
                app_image=t,
                nginx_image=nginx_images[t] if t in nginx_images else self._paired(t),
                deployed_at=f"t{i}",
                migrate_status="migrated",
                backups={SITE: backups[t]} if backups.get(t) else {},
            )
            for i, t in enumerate(tags)
        ]
        current_record = next((h for h in history if h.app_image == current), None) if current else None
        previous_record = next((h for h in history if h.app_image == previous), None) if previous else None
        state = Deployments(current=current_record, previous=previous_record, history=history)
        orch = make_orch(tmp_path, switch=SwitchConfig(keep_releases=keep_releases), deployments=state)
        orch.docker.rmi = MagicMock()
        return orch

    def test_an_empty_history_prunes_nothing(self, tmp_path):
        orch = make_orch(tmp_path, deployments=Deployments())
        assert orch.prune_releases() == {"entries": 0, "backups": [], "images": [], "kept": 0}
        orch.config.export_to_toml.assert_not_called()

    def test_keep_defaults_to_the_configured_retention(self, tmp_path):
        orch = self._pruner(tmp_path, ["repo:a", "repo:b", "repo:c"], keep_releases=2)
        summary = orch.prune_releases()
        assert summary["kept"] == 2
        assert summary["entries"] == 1
        assert [e.app_image for e in orch.config.deployments.history] == ["repo:b", "repo:c"]

    def test_an_explicit_keep_overrides_the_configured_retention(self, tmp_path):
        orch = self._pruner(tmp_path, ["repo:a", "repo:b", "repo:c"], keep_releases=99)
        assert orch.prune_releases(keep=1)["entries"] == 2

    def test_a_record_with_no_recorded_companion_contributes_only_its_app_image(self, tmp_path):
        """A record with no `nginx_image` (a pre-label bake, or one fm never paired) is pruned
        for its app image alone -- prune never falls back to deriving one, unlike before (see
        notes/image-pairing-design.md, "The rule")."""
        orch = self._pruner(tmp_path, ["untagged", "repo:b"], keep_releases=1, nginx_images={"untagged": None})
        summary = orch.prune_releases()
        assert summary["images"] == ["untagged"]
        orch.docker.rmi.assert_called_once_with("untagged", stream=False)

    def test_a_pruned_tag_is_removed_together_with_its_nginx_pair(self, tmp_path):
        orch = self._pruner(tmp_path, ["repo:a", "repo:b"], keep_releases=1)
        summary = orch.prune_releases()
        assert summary["images"] == ["repo:a", "repo-nginx:a"]
        assert [c.args[0] for c in orch.docker.rmi.call_args_list] == ["repo:a", "repo-nginx:a"]

    def test_a_tag_the_bench_can_still_switch_back_to_is_never_removed(self, tmp_path):
        orch = self._pruner(tmp_path, ["repo:a", "repo:b"], keep_releases=1, previous="repo:a")
        summary = orch.prune_releases()
        assert summary["entries"] == 1  # the row goes
        assert summary["images"] == []  # the artifact stays
        orch.docker.rmi.assert_not_called()

    def test_the_apps_from_is_protected_too(self, tmp_path):
        """``apps_from`` protects the APP image only: a mount bench it seeds runs the stock fm
        nginx image (`MountShape`), never a baked companion, so the pruned row's own nginx
        companion has no reason to survive just because its app image happens to be the seed."""
        orch = self._pruner(tmp_path, ["repo:a", "repo:b"], keep_releases=1)
        orch.config.apps_from = "repo:a"
        assert orch.prune_releases()["images"] == ["repo-nginx:a"]

    def test_an_image_another_benchs_current_uses_survives(self, tmp_path):
        """The B106-equivalent gap for prune: a nginx companion a NEIGHBOUR bench's current
        deployment still runs must survive this bench's own prune, even though nothing of
        THIS bench's kept history references it any more."""
        orch = self._pruner(tmp_path, ["repo:a", "repo:b"], keep_releases=1)
        (tmp_path / "neighbour").mkdir()
        (tmp_path / "neighbour" / "bench_config.toml").write_text(
            'name = "neighbour"\n\n[deployments.current]\napp_image = "other:z"\nnginx_image = "repo-nginx:a"\n'
        )
        summary = orch.prune_releases()
        assert summary["images"] == ["repo:a"]  # the shared companion stays; the app image goes
        orch.docker.rmi.assert_called_once_with("repo:a", stream=False)

    def test_a_neighbour_whose_config_cannot_be_read_stops_every_removal(self, tmp_path):
        """Same rule `fmx delete --delete-baked-images` uses: an unreadable neighbour must not
        shrink the in-use set, so prune removes no images this run rather than guess which one
        was safe. The row still prunes out of history -- only image removal is held back."""
        orch = self._pruner(tmp_path, ["repo:a", "repo:b"], keep_releases=1)
        (tmp_path / "broken").mkdir()
        (tmp_path / "broken" / "bench_config.toml").write_text("name = [this is not toml\n")

        summary = orch.prune_releases()

        assert summary["entries"] == 1
        assert summary["images"] == []
        orch.docker.rmi.assert_not_called()
        orch.config.export_to_toml.assert_called_once()

    def test_a_recorded_backup_dir_is_reported_and_deleted(self, tmp_path):
        backup_dir = tmp_path / "bench" / "backups" / "deploy-20240101000000"
        backup_dir.mkdir(parents=True)
        (backup_dir / "db.sql").write_text("dump")
        orch = self._pruner(
            tmp_path,
            ["repo:a", "repo:b"],
            keep_releases=1,
            backups={"repo:a": str(backup_dir / "db.sql")},
        )
        summary = orch.prune_releases()
        assert summary["backups"] == [str(backup_dir)]
        assert not backup_dir.exists()

    def test_a_backup_dir_that_is_not_a_deploy_dir_is_left_alone(self, tmp_path):
        other = tmp_path / "elsewhere"
        other.mkdir()
        (other / "db.sql").write_text("dump")
        orch = self._pruner(
            tmp_path,
            ["repo:a", "repo:b"],
            keep_releases=1,
            backups={"repo:a": str(other / "db.sql")},
        )
        assert orch.prune_releases()["backups"] == []
        assert other.exists()

    def test_dry_run_reports_without_deleting_or_rewriting_state(self, tmp_path):
        backup_dir = tmp_path / "bench" / "backups" / "deploy-20240101000000"
        backup_dir.mkdir(parents=True)
        orch = self._pruner(
            tmp_path,
            ["repo:a", "repo:b"],
            keep_releases=1,
            backups={"repo:a": str(backup_dir / "db.sql")},
        )
        summary = orch.prune_releases(dry_run=True)
        assert summary["entries"] == 1
        assert summary["images"] == ["repo:a", "repo-nginx:a"]
        assert backup_dir.exists()
        orch.docker.rmi.assert_not_called()
        orch.config.export_to_toml.assert_not_called()
        assert len(orch.config.deployments.history) == 2

    def test_a_short_history_writes_nothing_back(self, tmp_path):
        orch = self._pruner(tmp_path, ["repo:a"], keep_releases=7)
        assert orch.prune_releases()["entries"] == 0
        orch.config.export_to_toml.assert_not_called()


# ============================================================== health probes


@pytest.mark.usefixtures("no_sleep")
class TestHealthAndRunningProbes:
    def _probe(self, tmp_path, codes):
        orch = make_orch(tmp_path)
        orch.docker.compose.exec = MagicMock(
            side_effect=[c if isinstance(c, Exception) else SimpleNamespace(stdout=[c]) for c in codes],
        )
        return orch

    @pytest.mark.parametrize("code", ["200", "404", "503"])
    def test_server_up_codes_pass_the_gate(self, tmp_path, code):
        assert self._probe(tmp_path, [code])._health_check(retries=1) is True

    def test_a_bad_gateway_keeps_retrying_and_then_fails(self, tmp_path):
        orch = self._probe(tmp_path, ["502", "502", "200"])
        assert orch._health_check(retries=2) is False
        assert orch.docker.compose.exec.call_count == 2

    def test_an_exec_error_is_retried_not_fatal(self, tmp_path):
        orch = self._probe(tmp_path, [docker_error("not up yet"), "200"])
        assert orch._health_check(retries=2) is True

    def test_the_last_bad_code_is_named_for_the_give_up_message(self, tmp_path):
        """B39: a give-up message must name the last HTTP answer rather than drop it."""
        orch = self._probe(tmp_path, ["502", "502"])
        assert orch._health_check(retries=2) is False
        assert orch._health_check_answer_text() == "HTTP 502"

    def test_no_code_ever_answered_is_named_no_answer(self, tmp_path):
        orch = self._probe(tmp_path, [docker_error("not up yet"), docker_error("still not up")])
        assert orch._health_check(retries=2) is False
        assert orch._health_check_answer_text() == "no answer"

    def test_ensure_nginx_announces_the_restart(self, tmp_path):
        """B39: `_ensure_nginx` used to (re)start nginx with zero output; a successful
        restart must now be said with an effect line."""
        orch = make_orch(tmp_path)
        assert orch._ensure_nginx() == (True, None)
        orch.output.effect.assert_called_once_with("Started nginx")

    def test_ensure_nginx_warns_and_reports_failure_when_the_restart_itself_fails(self, tmp_path):
        """A recreate-swap used to swallow this and print "New containers are healthy" with
        nginx dead and nothing serving the site."""
        orch = make_orch(tmp_path)
        orch.docker.compose.up.side_effect = docker_error("compose unreachable")
        started, error = orch._ensure_nginx()
        assert started is False
        assert error is not None
        assert "compose unreachable" in error
        orch.output.effect.assert_not_called()
        assert any("Could not start nginx" in str(c.args) for c in orch.output.warning.call_args_list)

    def test_frappe_running_matches_the_canonical_container_by_name_and_state(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.compose.get_container_names.return_value = {"frappe": "shop-frappe"}
        orch.docker.compose.get_all_services_status.return_value = [
            {"Name": "shop-nginx", "State": "running"},
            {"Name": "shop-frappe", "State": "running"},
        ]
        assert orch._frappe_running() is True

    def test_a_stopped_frappe_is_not_running(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.compose.get_container_names.return_value = {"frappe": "shop-frappe"}
        orch.docker.compose.get_all_services_status.return_value = [
            {"Name": "shop-frappe", "State": "exited"},
        ]
        assert orch._frappe_running() is False

    def test_an_unreachable_daemon_reads_as_not_running(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.docker.compose.get_all_services_status.side_effect = docker_error("daemon gone")
        assert orch._frappe_running() is False


# ===================================================== per-site database config


class TestPerSiteDatabaseResolution:
    """``_external_db`` is answered PER SITE, and ``_db_manager`` follows that answer.

    One bench can serve one site on fm's own mariadb container and another on a server fm
    does not own. Resolving the entry once from the PRIMARY makes the external site's TLS
    handling a property of a DIFFERENT site's configuration: the client is handed no CA for a
    server that demands one, and the failure that follows carries no hint saying why.
    """

    def _mixed_bench(self, tmp_path, external_site):
        """A two-site bench where exactly ``external_site`` lives on an external server."""
        orch = make_orch(tmp_path, site_names=[SITE, SITE2])
        entry = DatabaseConfig(host="db.example", port=3306)
        orch.config.database[external_site] = entry
        return orch, entry

    def test_the_secondary_sites_entry_is_read_for_the_secondary_site(self, tmp_path):
        orch, entry = self._mixed_bench(tmp_path, SITE2)
        assert orch._external_db(SITE) is None
        assert orch._external_db(SITE2) is entry

    def test_the_primarys_entry_is_not_handed_to_the_secondary_site(self, tmp_path):
        """The mirror arrangement. Asked about a site on mariadb while the PRIMARY is the
        external one, the answer is still that site's own: None."""
        orch, entry = self._mixed_bench(tmp_path, SITE)
        assert orch._external_db(SITE) is entry
        assert orch._external_db(SITE2) is None

    def test_only_the_external_site_is_given_a_mysql_home(self, tmp_path):
        """The observable consequence. MYSQL_HOME is the only way the client learns a CA, so
        it has to name the CA of the site being talked to; mariadb gets None, whose
        certificate an external CA would not describe."""
        orch, _ = self._mixed_bench(tmp_path, SITE2)
        with (
            patch(
                "frappe_manager.site_manager.modules.deploy_orchestrator"
                ".DatabaseServerServiceInfo.import_from_bench",
                return_value=SimpleNamespace(name="sitedb"),
            ),
            patch("frappe_manager.site_manager.modules.deploy_orchestrator.MariaDBManager") as mariadb,
        ):
            orch._db_manager(SITE)
            orch._db_manager(SITE2)
        assert [call.kwargs["mysql_home"] for call in mariadb.call_args_list] == [
            None,
            db_tls.site_mysql_home(SITE2),
        ]

    def test_a_postgres_sites_manager_is_postgres(self, tmp_path):
        """BLOCKER 3: a site whose engine is postgres (fm's own server, no external record)
        must be dumped/restored through `PostgresManager`, never `MariaDBManager` -- the
        latter shells out `mariadb-dump` against a port nothing but postgres is listening on,
        and the switch's backup step silently gives up.
        """
        orch = make_orch(tmp_path)
        orch.config.internal_engines[SITE] = DatabaseEngine.postgres
        with (
            patch(
                "frappe_manager.site_manager.modules.deploy_orchestrator"
                ".DatabaseServerServiceInfo.import_from_bench",
                return_value=SimpleNamespace(name="sitedb"),
            ),
            patch("frappe_manager.site_manager.modules.deploy_orchestrator.MariaDBManager") as mariadb,
            patch("frappe_manager.site_manager.modules.deploy_orchestrator.PostgresManager") as postgres,
        ):
            manager, db_name = orch._db_manager(SITE)
        mariadb.assert_not_called()
        postgres.assert_called_once()
        assert manager is postgres.return_value
        assert db_name == "sitedb"

    def test_an_external_postgres_site_gets_its_installed_ca(self, tmp_path):
        """A CA installed for an external postgres site (same `install_site_ca` path every
        engine shares) is handed to `PostgresManager` as `sslrootcert`; one with no CA on
        file must not be forced into `PGSSLMODE=verify-full` against nothing."""
        orch = make_orch(tmp_path)
        orch.config.database[SITE] = DatabaseConfig(
            host="pg.example", port=5432, type=DatabaseEngine.postgres, ca="/host/ca.pem",
        )
        with (
            patch(
                "frappe_manager.site_manager.modules.deploy_orchestrator"
                ".DatabaseServerServiceInfo.import_from_bench",
                return_value=SimpleNamespace(name="sitedb"),
            ),
            patch("frappe_manager.site_manager.modules.deploy_orchestrator.PostgresManager") as postgres,
        ):
            orch._db_manager(SITE)
        assert postgres.call_args.kwargs["sslrootcert"] == db_tls.site_ca_container_path(SITE)

    def test_an_external_postgres_site_with_no_ca_is_not_forced_into_tls(self, tmp_path):
        orch = make_orch(tmp_path)
        orch.config.database[SITE] = DatabaseConfig(host="pg.example", port=5432, type=DatabaseEngine.postgres)
        with (
            patch(
                "frappe_manager.site_manager.modules.deploy_orchestrator"
                ".DatabaseServerServiceInfo.import_from_bench",
                return_value=SimpleNamespace(name="sitedb"),
            ),
            patch("frappe_manager.site_manager.modules.deploy_orchestrator.PostgresManager") as postgres,
        ):
            orch._db_manager(SITE)
        assert postgres.call_args.kwargs["sslrootcert"] is None


# ==================================================================== backup


class TestBackupStep:
    def _backupper(
        self,
        tmp_path,
        running=True,
        db_name="shopdb",
        export_error=None,
        external=False,
        site_names=None,
    ):
        """``db_name`` is one schema name for every site, or a ``{site: name}`` mapping."""
        orch = make_orch(tmp_path, site_names=site_names)
        sites_dir = orch.bench_path / "workspace" / "frappe-bench" / "sites"
        for site in orch.sites:
            (sites_dir / site).mkdir(parents=True, exist_ok=True)
            (sites_dir / site / "site_config.json").write_text("{}")
        (sites_dir / "common_site_config.json").write_text("{}")
        orch._frappe_running = MagicMock(return_value=running)
        manager = MagicMock()
        manager.db_export.side_effect = export_error
        names = db_name if isinstance(db_name, dict) else dict.fromkeys(orch.sites, db_name)
        orch._db_manager = MagicMock(side_effect=lambda site: (manager, names[site]))
        if external:
            orch.config.database[SITE] = SimpleNamespace(host="db.example", port=3306)
        return orch, manager

    def _writes_the_dump(self, orch):
        """A ``db_export`` side effect that really writes the container-side dump file."""

        def _export(_db_name, container_path):
            host = orch.bench_path / "workspace" / Path(container_path).relative_to("/workspace")
            host.write_text("DUMP")

        return _export

    def test_config_snapshots_are_taken_even_when_the_dump_never_lands(self, tmp_path):
        """These are host-side file copies that never needed the container, so they land even
        on a run where every site's dump comes back empty (here: no ``db_export`` side effect
        writes the container-side file, the same "dump file never appeared" give-up arm as
        everywhere else in this class)."""
        orch, _ = self._backupper(tmp_path, site_names=[SITE, SITE2])
        target = tmp_path / "out"
        assert orch._backup_all(target) == {}
        assert (target / "common_site_config.json").exists()
        assert (target / f"{SITE}__site_config.json").exists()
        assert (target / f"{SITE2}__site_config.json").exists()

    def test_a_stopped_container_still_attempts_the_dump(self, tmp_path):
        """The frappe-stopped short-circuit is gone: `_backup_all` no longer checks
        `_frappe_running` at all. Each site's manager is still asked to export --
        `db_export`'s own `_compose_exec_or_run` falls back to a one-shot `compose run` when
        the service is down, so a stopped container is the manager's problem, not this
        caller's."""
        orch, manager = self._backupper(tmp_path, running=False)
        manager.db_export.side_effect = self._writes_the_dump(orch)
        target = tmp_path / "out"
        assert orch._backup_all(target) == {SITE: target / "db-shopdb.sql"}
        manager.db_export.assert_called_once()

    def test_an_unresolvable_db_name_skips_the_dump(self, tmp_path):
        orch, manager = self._backupper(tmp_path, db_name=None)
        assert orch._backup_all(tmp_path / "out") == {}
        manager.db_export.assert_not_called()

    def test_a_successful_dump_is_moved_into_the_backup_dir(self, tmp_path):
        orch, manager = self._backupper(tmp_path)
        logs = orch.bench_path / "workspace" / "frappe-bench" / "logs"
        manager.db_export.side_effect = self._writes_the_dump(orch)
        target = tmp_path / "out"
        assert orch._backup_all(target) == {SITE: target / "db-shopdb.sql"}
        assert (target / "db-shopdb.sql").read_text() == "DUMP"
        assert not (logs / f"deploy-db-backup-{SITE}.sql").exists()

    def test_every_site_is_dumped_and_the_mapping_is_keyed_by_site(self, tmp_path):
        """The whole point of the change: N sites means N schemas, so N dumps.

        A switch that backed up only the primary left every other site with new code over an
        old schema and nothing to roll back to. The dump paths are keyed by the site's own
        schema name, so two sites can never race through one path.
        """
        orch, manager = self._backupper(
            tmp_path,
            site_names=[SITE, SITE2],
            db_name={SITE: "shopdb", SITE2: "warehousedb"},
        )
        manager.db_export.side_effect = self._writes_the_dump(orch)
        target = tmp_path / "out"
        assert orch._backup_all(target) == {
            SITE: target / "db-shopdb.sql",
            SITE2: target / "db-warehousedb.sql",
        }
        assert [c.args[0] for c in manager.db_export.call_args_list] == ["shopdb", "warehousedb"]
        assert [c.args[0] for c in orch._db_manager.call_args_list] == [SITE, SITE2]

    def test_one_site_failing_its_dump_leaves_only_that_site_out(self, tmp_path):
        """Absent from the mapping, never mapped to None: the caller counts the mapping against
        the site list to decide whether the rollback set is complete."""
        orch, manager = self._backupper(
            tmp_path,
            site_names=[SITE, SITE2],
            db_name={SITE: "shopdb", SITE2: None},
        )
        manager.db_export.side_effect = self._writes_the_dump(orch)
        target = tmp_path / "out"
        assert orch._backup_all(target) == {SITE: target / "db-shopdb.sql"}

    def test_a_dump_that_never_appeared_yields_no_backup_path(self, tmp_path):
        orch, _ = self._backupper(tmp_path)
        assert orch._backup_all(tmp_path / "out") == {}

    def test_an_export_failure_continues_the_deploy_without_a_dump(self, tmp_path):
        orch, _ = self._backupper(tmp_path, export_error=docker_error("access denied"))
        assert orch._backup_all(tmp_path / "out") == {}
        assert any("DB export failed" in str(c.args) for c in orch.output.warning.call_args_list)

    def test_an_external_export_failure_adds_the_tls_hint(self, tmp_path):
        orch, _ = self._backupper(tmp_path, export_error=docker_error("access denied"), external=True)
        orch._backup_all(tmp_path / "out")
        warned = " ".join(str(c.args) for c in orch.output.warning.call_args_list)
        assert "ca-bundle.pem" in warned


class TestPruneWithoutADeploy:
    """`fm prune` reaches `prune_releases` without going through a deploy.

    Retention used to be read off `self.switch_config`, which only `_require_image_mode` sets and
    only the deploy paths call, so `fm prune` on an image bench died with an AttributeError on a
    NoneType before printing a plan.
    """

    def test_prune_releases_resolves_retention_on_its_own(self, tmp_path):
        history = [
            Deployment(app_image=f"repo:{t}", nginx_image=f"repo-nginx:{t}", deployed_at=t, migrate_status="migrated")
            for t in ("a", "b", "c")
        ]
        orch = make_orch(tmp_path, deployments=Deployments(current=history[-1], history=history))
        orch.docker.rmi = MagicMock()

        summary = orch.prune_releases(dry_run=True)

        assert summary["kept"] >= 1
