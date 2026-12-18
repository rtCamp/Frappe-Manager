"""The order of `fm create`'s phases, and what each one is allowed to skip.

`BenchOrchestrator.create_bench` is a pipeline of ordered phases, and the ORDER is the contract.
Two bugs this month came out of it: a config file written after the thing that reads it, and a
directory created before the image copy that has to precede it. Neither is visible in a test that
only checks the happy path finished, so these tests pin the sequence itself -- which phase runs
before which, where the external-database probe sits relative to provisioning, when the per-site
`site_config.json` is written relative to `bench new-site`, and which phases are skipped on the
attach and bench-only paths.

Everything is characterization: it pins what the code does TODAY so a later refactor that reorders
a side effect fails here instead of in someone's database. Docker is never reached; every
container channel is a recorder and the phase methods that only exist to talk to Docker are
stubbed with recorders of their own, so the assertions are about sequence and arguments.

Two layers:
- skeleton: the phase methods are stubbed, so the recorded event list IS `create_bench`'s
  orchestration (which phases, in which order, on which path).
- inner: the phase under test runs for real against a recording bench, so ordering WITHIN a phase
  (directories before compose, site file before new-site, re-check before provisioning) is pinned.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from frappe_manager import CONTAINER_SITES_DIR
from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.site_manager.bench_config import (
    BenchConfig,
    BenchRuntime,
    Deployment,
    Deployments,
    InProgressDeploy,
    SiteConfig,
    SwitchConfig,
)
from frappe_manager.site_manager.exceptions import BenchException, BenchOperationException
from frappe_manager.site_manager.modules import db_probe, db_tls
from frappe_manager.site_manager.modules.bench_orchestrator import (
    BENCH_SERVER_PROBE_EXEC_TIMEOUT_SECONDS,
    BenchOrchestrator,
    missing_web_containers,
)
from frappe_manager.site_manager.site import Bench

SITE = "app.example.com"
SCHEMA = "app_prod"
DB_HOST = "mydb.example.com"
SITE_PASSWORD = "site-db-secret"
ADMIN_USER = "fmadmin"
ADMIN_PASSWORD = "admin-secret"
IMAGE_TAG = "ghcr.io/fm/app:v1"
IMAGE_NGINX_TAG = "ghcr.io/fm/app-nginx:v1"

_TOP_LEVEL = [
    f'name = "{SITE}"',
    "developer_mode = false",
    "admin_tools = false",
    'environment = "prod"',
]

_APPS_TABLE = """
[[apps]]
name = "erpnext"
repo = "frappe/erpnext"
"""

# Every bench fm creates records its site here, and the per-site things (the external database,
# the alias domains) hang off this entry rather than off the bench.
_SITES_TABLE = f"""
[sites."{SITE}"]
"""

_EXTERNAL_TABLE = f"""
[sites."{SITE}".database]
host = "{DB_HOST}"
name = "{SCHEMA}"
user = "app_svc"
"""


# --------------------------------------------------------------------------- config + probe fakes


def _config(
    tmp_path: Path,
    *,
    external: bool = False,
    runtime: str = "mount",
    apps_from: str | None = None,
    ca: str | None = None,
) -> BenchConfig:
    top = list(_TOP_LEVEL)
    if runtime == "image":
        top += ['runtime = "image"', 'image = "ghcr.io/fm/app"']
    if apps_from:
        top.append(f'apps_from = "{apps_from}"')
    # Order matters: bare keys after a table header would land inside that table.
    toml = "\n".join(top) + _APPS_TABLE + _SITES_TABLE
    if external:
        toml += _EXTERNAL_TABLE
        if ca:
            toml += f'ca = "{ca}"\n'
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "bench_config.toml"
    path.write_text(toml)
    config = BenchConfig.import_from_toml(path)
    if external:
        config.db_password = SITE_PASSWORD
    if runtime == "image":
        config.deployments = Deployments(
            current=Deployment(
                app_image=IMAGE_TAG, nginx_image=IMAGE_NGINX_TAG, deployed_at="t0", migrate_status="migrated"
            )
        )
    return config


def _probe_result(
    *,
    exists: bool,
    table_count: int = 0,
    is_frappe: bool = False,
    checks: tuple[db_probe.ProbeCheck, ...] | None = None,
) -> db_probe.ProbeResult:
    return db_probe.ProbeResult(
        checks=checks or (db_probe.ProbeCheck(db_probe.CHECK_CONNECT, db_probe.CheckStatus.ok, "connected"),),
        schema=db_probe.SchemaState(
            exists=exists,
            table_count=table_count,
            is_frappe=is_frappe,
            installed_apps=("frappe", "erpnext") if is_frappe else (),
        ),
        server_enforces_tls=False,
        tls_in_force=False,
        user_exists=exists,
    )


# `decide_flow` stays real everywhere: the flow decision is the thing under test, the server
# round trip is not. These are the three shapes it turns into the three flows.
ABSENT = {"exists": False}
EMPTY = {"exists": True, "table_count": 0}
FRAPPE_SITE = {"exists": True, "table_count": 412, "is_frappe": True}


class _Events(list):
    """An ordered log of everything the create did, plus helpers to assert on the order."""

    def hook(self, label: str, *, result=None, formatter=None):
        def side_effect(*args, **kwargs):
            self.append(formatter(*args, **kwargs) if formatter else label)
            return result

        return side_effect

    def at(self, prefix: str) -> int:
        for index, event in enumerate(self):
            if event.startswith(prefix):
                return index
        raise AssertionError(f"{prefix!r} never happened. Events: {list(self)}")

    def has(self, prefix: str) -> bool:
        return any(event.startswith(prefix) for event in self)

    def before(self, first: str, second: str) -> None:
        assert self.at(first) < self.at(second), f"{first!r} must precede {second!r}. Events: {list(self)}"

    def only(self, *prefixes: str) -> list[str]:
        return [event for event in self if event.startswith(prefixes)]


class _Harness:
    """A bench whose every collaborator records into one ordered event list.

    `bench.path` is a real directory under tmp_path so the phases that create directories really
    create them, which is how "the directory existed by the time X ran" becomes assertable.
    """

    def __init__(self, config: BenchConfig, tmp_path: Path):
        self.events = _Events()
        self.config = config
        self.root = tmp_path / "benches" / SITE
        self.probe_calls: list[dict] = []
        self.probe_results: list[db_probe.ProbeResult] = []
        self.stage_two_calls: list[dict] = []
        self.written_site_configs: list[dict] = []
        self.saved_switch: list[object] = []
        self.compose_run_kwargs: list[dict] = []
        self.compose_exec_kwargs: list[dict] = []
        self.remove_status = True
        self.bench = self._bench(config)

    # ------------------------------------------------------------------ bench
    @property
    def sites_dir(self) -> Path:
        return self.root / "workspace" / "frappe-bench" / "sites"

    def _bench(self, config: BenchConfig):
        events = self.events
        bench = MagicMock()
        # A real Bench derives all three from one string today, so a mock that sets only `name`
        # would hand a MagicMock to any caller that correctly asks for the site or the domain.
        # Setting them together is what keeps this harness honest about which role it is standing
        # in for, and the day they diverge these become three different values here too.
        bench.name = SITE
        bench.site_name = SITE
        bench.primary_domain = SITE
        bench.domains = [SITE]
        bench.path = self.root
        bench.bench_config = config
        bench.exists = True

        bench.docker_ops.check_required_docker_images_available.side_effect = events.hook("check_images")
        bench.generate_compose.side_effect = events.hook(
            "generate_compose", formatter=lambda *_a, **_k: f"generate_compose(bench_dir_exists={self.root.is_dir()})"
        )
        bench.create_compose_dirs.side_effect = events.hook(
            "create_compose_dirs", formatter=lambda **kw: f"create_compose_dirs(copy_runtimes={kw['copy_runtimes']})"
        )
        bench.docker_client.images.return_value = []
        bench.docker_client.pull.side_effect = events.hook(
            "pull", result=SubprocessOutput([], [], [], 0), formatter=lambda image, **_k: f"pull({image})"
        )
        bench.set_common_bench_config.side_effect = events.hook("common_site_config")
        bench.sync_bench_common_site_config.side_effect = events.hook("sync_common_site_config")
        bench.supervisor.setup_supervisor.side_effect = events.hook("setup_supervisor")
        bench.supervisor.is_supervisord_running.return_value = True

        bench.docker_client.compose.up.side_effect = events.hook(
            "compose_up", formatter=lambda **_kw: f"compose_up(site_dir_exists={(self.sites_dir / SITE).is_dir()})"
        )
        bench.docker_client.compose.run.side_effect = self._compose_run
        bench.docker_client.compose.exec.side_effect = self._compose_exec
        bench.workers.docker_client.compose.up.side_effect = events.hook("workers_up")

        bench.site_manager.wait_for_required_services.side_effect = events.hook("wait_for_services")
        bench.site_manager.check_redis_identity_collision.side_effect = events.hook("check_redis_identity")
        bench.site_manager.create_bench_site.side_effect = events.hook("new-site")
        bench.site_manager.create_site_dirs.side_effect = events.hook("create_site_dirs")
        bench.site_manager.provision_external_schema.side_effect = events.hook(
            "provision_external_schema",
            formatter=lambda **kw: f"provision_external_schema(admin_user={kw['admin_user']},site={kw['site']})",
        )

        bench.create_bench_site_config.side_effect = self._write_site_config
        bench.set_bench_site_config.side_effect = events.hook("set_bench_site_config")
        bench.sync_bench_config_configuration.side_effect = events.hook("sync_bench_config_configuration")
        bench.sync_workers_compose.side_effect = events.hook(
            "sync_workers_compose", formatter=lambda **kw: f"sync_workers_compose(start={kw.get('start')})"
        )
        bench.apply_upload_limit.side_effect = events.hook("apply_upload_limit")
        bench.apply_hsts.side_effect = events.hook("apply_hsts")
        bench.save_bench_config.side_effect = self._save_bench_config
        bench.is_bench_created.return_value = True

        bench.app_manager.bench_cli_cmd = ["bench"]
        bench.app_manager.install_apps_to_site.side_effect = events.hook("install_apps_to_site")
        bench.app_manager._container_run.side_effect = events.hook(
            "container_run", formatter=lambda command, **_k: f"container_run({command})"
        )
        bench.info.side_effect = events.hook("info")
        bench.remove_bench.side_effect = lambda **kw: (events.append("remove_bench"), self.remove_status)[1]

        # `start_bench` and the alias-domain workflow, whose collaborators are disjoint from the
        # create's. Defaults are the plainest bench: no admin tools, no workers compose, nginx up.
        bench.docker_ops.start.side_effect = events.hook(
            "docker_ops_start",
            formatter=lambda **kw: f"docker_ops_start(services={kw['services']},force_recreate={kw['force_recreate']})",
        )
        bench.docker_ops.render_image_compose.side_effect = events.hook(
            "render_image_compose", formatter=lambda *a, **_k: f"render_image_compose({a[0]!r})"
        )
        bench.admin_tools.compose_file_manager.compose_path.exists.return_value = False
        bench.admin_tools.is_running.return_value = True
        bench.admin_tools.enable.side_effect = events.hook(
            "admin_tools_enable",
            formatter=lambda **kw: f"admin_tools_enable(force_recreate_container={kw['force_recreate_container']})",
        )
        bench._is_service_running.return_value = True
        bench.workers.compose_file_manager.exists.return_value = False
        bench.install_dev_packages.side_effect = events.hook("install_dev_packages")
        bench.remove_dev_packages.side_effect = events.hook("remove_dev_packages")
        bench.docker_client.compose.stop.side_effect = events.hook("compose_stop")
        return bench

    # ------------------------------------------------------------------ recorders
    def _compose_run(self, **kwargs) -> SubprocessOutput:
        self.compose_run_kwargs.append(kwargs)
        self.events.append(f"compose_run({kwargs.get('command')})")
        return SubprocessOutput(stdout=[], stderr=[], combined=[], exit_code=0)

    def _compose_exec(self, **kwargs) -> SubprocessOutput:
        self.compose_exec_kwargs.append(kwargs)
        self.events.append(f"compose_exec({kwargs.get('command')})")
        return SubprocessOutput(stdout=["200"], stderr=[], combined=["200"], exit_code=0)

    def _write_site_config(self, data: dict, site: str | None = None) -> None:
        self.written_site_configs.append(dict(data))
        self.events.append("write_site_config")

    def _save_bench_config(self, *_a, **_k) -> None:
        switch = self.config.switch
        self.saved_switch.append(None if switch is None else switch.migrate)
        self.events.append(f"save_bench_config(migrate={None if switch is None else switch.migrate})")

    # ------------------------------------------------------------------ orchestrator
    def orchestrator(self, *, real: tuple[str, ...] = ()) -> BenchOrchestrator:
        """`real` names the phases to run for real; the rest become recorders."""
        orchestrator = BenchOrchestrator(self.bench, output_handler=MagicMock())
        self.output = orchestrator.output
        self.output.prompt_ask.return_value = "no"

        stubs = {
            "_phase1_prepare_structure": None,
            "_external_database_gate": None,
            "_phase2_initialize_bench": None,
            "_phase2_seed_from_image": None,
            "_phase3_start_and_verify_bench": None,
            "_phase4_create_site": None,
            "_phase5_finalize": None,
            "confirm_proxy_serving": None,
            "confirm_proxy_serving_domains": None,
            "_phase6_install_apps": True,
            "_skip_phase6_for_attach": True,
            "_report_bench_only_created": None,
            "_create_image_bench": None,
            "_recheck_external_schema": None,
            "_provision_external_schema": None,
            "_attach_existing_site": None,
            "_handle_creation_failure": None,
        }
        for name, result in stubs.items():
            if name in real:
                continue
            formatter = None
            if name == "_phase4_create_site":
                formatter = lambda *_a, **_kw: "phase4_create_site"  # noqa: E731
            if name == "_phase3_start_and_verify_bench":
                formatter = lambda *_a, **_k: (  # noqa: E731
                    f"phase3_start_and_verify_bench(site_dir_exists={(self.sites_dir / SITE).is_dir()})"
                )
            # A MagicMock so a test can also assert on call counts and arguments, wrapping the
            # recorder so the ordered event list stays the primary evidence.
            stub = MagicMock(side_effect=self.events.hook(name.lstrip("_"), result=result, formatter=formatter))
            setattr(orchestrator, name, stub)
        return orchestrator

    def reraising_orchestrator(self, *, real: tuple[str, ...] = ()) -> BenchOrchestrator:
        """`create_bench` funnels every exception into `_handle_creation_failure`, which swallows
        it. Re-raise so a broken fake surfaces instead of a silently truncated pipeline."""
        orchestrator = self.orchestrator(real=real)

        def _reraise(exception: Exception, *, remove_on_failure: bool = False):
            self.events.append(f"handle_creation_failure({type(exception).__name__})")
            raise exception

        orchestrator._handle_creation_failure = _reraise  # type: ignore[method-assign]
        return orchestrator

    # ------------------------------------------------------------------ probe fakes
    def stage_one_returns(self, monkeypatch, *shapes: dict) -> None:
        """One `probe_stage_one` reply per call, in order: the gate's, then the re-check's."""
        replies = [_probe_result(**shape) for shape in shapes]

        def fake(_runner, **kwargs) -> db_probe.ProbeResult:
            self.probe_calls.append(kwargs)
            self.events.append("probe_stage_one")
            reply = replies[min(len(self.probe_calls) - 1, len(replies) - 1)]
            self.probe_results.append(reply)
            return reply

        monkeypatch.setattr(db_probe, "probe_stage_one", fake)

    def stage_two_returns(self, monkeypatch, shape: dict) -> None:
        def fake(_runner, **kwargs) -> db_probe.ProbeResult:
            self.stage_two_calls.append(kwargs)
            self.events.append("probe_stage_two")
            return _probe_result(**shape)

        monkeypatch.setattr(db_probe, "probe_stage_two", fake)


@pytest.fixture(autouse=True)
def _no_real_benches(monkeypatch, tmp_path):
    """`_report_attach_warnings` scans fm's bench directory; point it at an empty one."""
    monkeypatch.setattr("frappe_manager.CLI_BENCHES_DIRECTORY", tmp_path / "fm-benches")


@pytest.fixture(autouse=True)
def _no_sleeping(monkeypatch):
    """`verify_bench_server_responding` sleeps between retries. Not in a unit test it doesn't."""
    monkeypatch.setattr("frappe_manager.site_manager.modules.bench_orchestrator.time.sleep", lambda _s: None)


def _fake_image_transport(monkeypatch, apps: str = "frappe\nerpnext\n") -> _Events:
    """The two registry calls the image and seed paths make, recorded rather than performed."""
    calls = _Events()

    monkeypatch.setattr(
        "frappe_manager.site_manager.modules.transport.fetch_image",
        lambda *_a, **_k: calls.append("fetch_image"),
    )
    monkeypatch.setattr(
        "frappe_manager.site_manager.modules.transport.fetch_one",
        lambda *_a, **_k: calls.append("fetch_image"),
    )
    monkeypatch.setattr(
        "frappe_manager.site_manager.modules.workspace_seed.materialize_workspace_from_image",
        lambda *_a, **_k: calls.append("materialize_workspace"),
    )

    def fake_cp(_tag, _src, dest, _client):
        calls.append(f"host_run_cp(site_dir_exists={(Path(dest).parent / SITE).is_dir()})")
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_text(apps)

    monkeypatch.setattr("frappe_manager.utils.docker.host_run_cp", fake_cp)
    return calls


def _fail(orchestrator: BenchOrchestrator, message: str, *, remove_on_failure: bool = False) -> None:
    """Drive `_handle_creation_failure` the way `create_bench` does: from inside an `except`
    block, because it formats the live traceback."""
    try:
        raise RuntimeError(message)
    except RuntimeError as exception:
        orchestrator._handle_creation_failure(exception, remove_on_failure=remove_on_failure)


# --------------------------------------------------------------------------- skeleton: phase order


def test_a_mount_create_runs_the_phases_in_this_exact_order(tmp_path):
    """The pipeline, top to bottom. Image availability is checked before phase 1 touches the disk,
    and the external-database gate sits between phase 1 and phase 2 -- ahead of every expensive
    step and every connection."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator().create_bench()

    assert list(harness.events) == [
        "check_images",
        "phase1_prepare_structure",
        "external_database_gate",
        "phase2_initialize_bench",
        "phase3_start_and_verify_bench(site_dir_exists=False)",
        # The B24 early record: `[sites]`/`[site_creation]` saved to disk before `new-site` runs,
        # so a kill after it leaves fmx's own record behind instead of nothing.
        "save_bench_config(migrate=None)",
        "phase4_create_site",
        "phase5_finalize",
        "phase6_install_apps",
        "info",
    ]


def test_the_create_pipeline_applies_the_configured_upload_limit(tmp_path):
    """The gap that produced the bug: `upload_limit` was persisted at create and applied by nothing,
    so a new bench advertised its limit while nginx enforced its own 1M default and answered 413.

    Phase 5 is the earliest point where both targets exist: the site (site_config.json) and the
    served domain (the proxy vhost). The bench nginx conf is not checked here because it is an
    fm-managed conf written by ensure_fm_nginx_confs, which generate_compose already drives.
    """
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator(real=("_phase5_finalize",)).create_bench()

    assert harness.events.has("apply_upload_limit") is True
    harness.bench.apply_upload_limit.assert_called_once_with()


def test_a_bench_only_create_still_applies_the_upload_limit(tmp_path):
    """`apply_upload_limit` already no-ops when there is no site config to act on (see its own
    docstring), so phase 5 runs it unconditionally rather than special-casing bench-only: nothing
    left to skip here that the method does not already skip itself."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator(real=("_phase5_finalize",)).create_bench(bench_only=True)

    harness.bench.apply_upload_limit.assert_called_once_with()


def test_the_create_pipeline_applies_the_configured_hsts_override(tmp_path):
    """Same gap as the upload limit, for the header the proxy is supposed to strip and replace:
    `hsts` was persisted at create and applied by nothing, so a new bench with an `hsts` value
    configured still relayed the bench's own hardcoded `Strict-Transport-Security` unstripped
    until an unrelated `fm start`."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator(real=("_phase5_finalize",)).create_bench()

    assert harness.events.has("apply_hsts") is True
    harness.bench.apply_hsts.assert_called_once_with()


def test_a_bench_only_create_still_applies_hsts(tmp_path):
    """Same reasoning as the upload limit: `apply_hsts` already no-ops before the proxy's vhostd
    dir exists, so bench-only calls it too rather than duplicating that no-op decision here."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator(real=("_phase5_finalize",)).create_bench(bench_only=True)

    harness.bench.apply_hsts.assert_called_once_with()


def test_the_image_check_happens_outside_the_try_so_it_is_not_a_creation_failure(tmp_path):
    """`check_required_docker_images_available` is called BEFORE the try block, so a missing image
    propagates to the caller instead of being turned into a cleanup-and-remove."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.docker_ops.check_required_docker_images_available.side_effect = RuntimeError("no images")
    orchestrator = harness.orchestrator()

    with pytest.raises(RuntimeError, match="no images"):
        orchestrator.create_bench()

    assert harness.events.has("phase1_prepare_structure") is False
    orchestrator._handle_creation_failure.assert_not_called()


def test_a_bench_only_create_runs_bench_setup_but_stops_before_the_site(tmp_path):
    """Phase 1, phase 2 and phase 3 all still run: the workspace, the cloned apps and the running
    containers ARE the bench, and `fm create BENCH/SITE` afterwards needs them already there --
    there is no later code path that runs phase 2. Only the site-dependent steps (the gate,
    phase 4, phase 6) are skipped."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator().create_bench(bench_only=True)

    assert list(harness.events) == [
        "check_images",
        "phase1_prepare_structure",
        "phase2_initialize_bench",
        "phase3_start_and_verify_bench(site_dir_exists=False)",
        "phase5_finalize",
        "report_bench_only_created",
    ]


def test_bench_only_calls_phase_three_and_five_exactly_like_a_full_create_would(tmp_path):
    """Decision: phase 3 takes no `bench_only` flag at all. Its health check already treats a
    site that is not there YET (every normal create, before phase 4 runs) and a site that will
    never exist THIS RUN (bench-only) identically -- both resolve to the same `IncorrectSitePath`
    404 (see the docstring on `_phase3_start_and_verify_bench`). Phase 5's stricter `200 OK`
    check is the one that needs to know the difference, so it alone takes the flag."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.reraising_orchestrator()

    orchestrator.create_bench(bench_only=True)

    orchestrator._phase3_start_and_verify_bench.assert_called_once_with()
    orchestrator._phase5_finalize.assert_called_once_with(bench_only=True)


def test_bench_only_clones_requested_apps_but_never_installs_them_into_a_site(tmp_path, monkeypatch):
    """`--apps` cloning is `provision`'s job in phase 2 (bench-level: `apps/`, the venv, built
    assets), and phase 2 still runs on a bench-only create. Installing an app INTO a site is
    phase 6's job, and phase 6 never runs here because there is no site to install into."""
    harness = _Harness(_config(tmp_path), tmp_path)
    provisioned: list[str] = []
    monkeypatch.setattr(
        "frappe_manager.site_manager.modules.bench_orchestrator.provision",
        lambda _app_manager, apps_list, **_kw: provisioned.extend(a.name for a in apps_list),
    )

    harness.reraising_orchestrator(real=("_phase2_initialize_bench",)).create_bench(bench_only=True)

    assert "erpnext" in provisioned
    assert harness.events.has("phase6_install_apps") is False
    assert harness.bench.app_manager.install_apps_to_site.called is False


def test_a_bench_only_create_ignores_an_external_database_entry(tmp_path):
    """No probe on the bench-only path: it creates no site, so there is nothing to preflight."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)

    harness.reraising_orchestrator().create_bench(bench_only=True)

    assert harness.events.has("external_database_gate") is False


def test_an_image_runtime_leaves_the_mount_pipeline_after_phase_one(tmp_path):
    """Phase 1 is shared; everything after it is the image path's own sequence, so the mount
    phases 2 and 3 are never reached from `create_bench`."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)

    harness.reraising_orchestrator().create_bench()

    assert list(harness.events) == ["check_images", "phase1_prepare_structure", "create_image_bench"]


def test_a_apps_from_replaces_phase_two_with_the_seeded_variant(tmp_path):
    """Seeded creates materialize the workspace from an image instead of provisioning it, and the
    gate still sits between phase 1 and that substitution."""
    harness = _Harness(_config(tmp_path, apps_from="ghcr.io/fm/seed:v1"), tmp_path)

    harness.reraising_orchestrator().create_bench()

    assert harness.events.has("phase2_initialize_bench") is False
    harness.events.before("external_database_gate", "phase2_seed_from_image")
    harness.events.before("phase2_seed_from_image", "phase3_start_and_verify_bench")


def test_a_seeded_create_clears_the_route_cache_after_the_apps_are_in(tmp_path):
    """The phase-3 health probe hits the server before the site exists and Frappe caches that
    route miss, so a seeded create flushes it -- after phase 6, before `info`."""
    harness = _Harness(_config(tmp_path, apps_from="ghcr.io/fm/seed:v1"), tmp_path)

    harness.reraising_orchestrator().create_bench()

    harness.events.before("phase6_install_apps", f"container_run(bench --site {SITE} clear-cache)")
    harness.events.before(f"container_run(bench --site {SITE} clear-cache)", "info")


def test_a_plain_create_does_not_clear_the_route_cache(tmp_path):
    """Control: the flush is specific to the seeded path."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator().create_bench()

    assert harness.events.has("container_run") is False


def test_a_failing_clear_cache_does_not_fail_the_create(tmp_path):
    """Best effort: the cache flush is a convenience, and the bench is already complete."""
    harness = _Harness(_config(tmp_path, apps_from="ghcr.io/fm/seed:v1"), tmp_path)
    harness.bench.app_manager._container_run.side_effect = RuntimeError("exec failed")

    harness.reraising_orchestrator().create_bench()

    assert harness.events.has("handle_creation_failure") is False
    assert harness.events.has("info") is True


def test_a_localhost_bench_is_not_told_to_edit_the_hosts_file(tmp_path):
    """`.localhost` resolves without a hosts entry, so the notice is suppressed."""
    harness = _Harness(_config(tmp_path), tmp_path)
    # Renaming the bench renames its one site and its domain with it, exactly as production
    # does while they are the same string.
    harness.bench.name = "local.localhost"
    harness.bench.site_name = "local.localhost"
    harness.bench.primary_domain = "local.localhost"
    harness.bench.domains = ["local.localhost"]

    harness.reraising_orchestrator().create_bench()

    printed = " ".join(str(call) for call in harness.output.print.call_args_list)
    assert "hosts file" not in printed


def test_a_public_domain_is_told_to_edit_the_hosts_file(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator().create_bench()

    printed = " ".join(str(call) for call in harness.output.print.call_args_list)
    assert "hosts file" in printed


def test_a_bench_without_admin_tools_is_told_how_to_turn_them_on(tmp_path):
    """Adminer is a database console on the bench's own hostname, and a dev bench is not always a
    laptop: `admin_tools` defaults off now, so naming the escape hatch is the whole cost of that
    default."""
    harness = _Harness(_config(tmp_path), tmp_path)
    assert harness.config.admin_tools is False

    harness.reraising_orchestrator().create_bench()

    printed = " ".join(str(call) for call in harness.output.print.call_args_list)
    assert "fmx tools enable" in printed
    assert SITE in printed


def test_a_bench_with_admin_tools_already_on_gets_no_hint(tmp_path):
    """The hint is for the off default; a bench that explicitly asked for the tools already has
    them, so repeating the command back would be noise."""
    config = _config(tmp_path)
    config.admin_tools = True
    harness = _Harness(config, tmp_path)

    harness.reraising_orchestrator().create_bench()

    printed = " ".join(str(call) for call in harness.output.print.call_args_list)
    assert "fmx tools enable" not in printed


def test_a_failed_phase_six_offers_to_remove_the_bench(tmp_path):
    """A create whose apps did not install offers to tear the bench down, then RAISES so the command
    exits nonzero. It used to fall off the end of the try and exit 0, leaving the operator a
    half-built bench and a shell that said success."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.reraising_orchestrator()
    orchestrator._phase6_install_apps = harness.events.hook("phase6_install_apps", result=False)

    with pytest.raises(BenchException):
        orchestrator.create_bench()

    assert harness.events.only("remove_bench", "info") == ["remove_bench"]


def test_declining_the_removal_still_prints_the_bench_info(tmp_path):
    """`remove_bench` returning False means the operator kept the bench; it gets described, and the
    create still fails, because the apps the operator asked for are not installed."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.remove_status = False
    orchestrator = harness.reraising_orchestrator()
    orchestrator._phase6_install_apps = harness.events.hook("phase6_install_apps", result=False)

    with pytest.raises(BenchException):
        orchestrator.create_bench()

    harness.events.before("remove_bench", "info")


def test_a_phase_five_failure_never_reaches_phase_six(tmp_path):
    """Every phase exception funnels into `_handle_creation_failure`, and the phases after the
    failure do not run."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator()
    orchestrator._phase5_finalize = MagicMock(side_effect=RuntimeError("workers exploded"))

    orchestrator.create_bench()

    assert harness.events.has("phase6_install_apps") is False
    orchestrator._handle_creation_failure.assert_called_once()
    assert isinstance(orchestrator._handle_creation_failure.call_args[0][0], RuntimeError)


# --------------------------------------------------------------------------- phase 1, for real


def test_phase_one_creates_the_bench_directory_before_generating_the_compose_file(tmp_path):
    """The compose generator writes into the bench directory, so the directory comes first."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase1_prepare_structure",)).create_bench()

    assert harness.root.is_dir()
    harness.events.before("generate_compose(bench_dir_exists=True)", "create_compose_dirs")


def test_phase_one_stamps_the_environment_into_the_compose_inputs(tmp_path):
    """FRAPPE_ENV is injected into the frappe service's environment, not left to the template."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase1_prepare_structure",)).create_bench()

    inputs = harness.bench.generate_compose.call_args[0][0]
    assert inputs["environment"]["frappe"]["FRAPPE_ENV"] == "prod"


def test_phase_one_prepares_everything_before_anything_connects(tmp_path):
    """Directories and the compose file exist before the first container command, which is what
    lets the probe reach the server over the bench's real networks."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    orchestrator = harness.reraising_orchestrator(real=("_phase1_prepare_structure",))

    orchestrator.create_bench()

    harness.events.before("create_compose_dirs", "external_database_gate")
    harness.events.before("create_compose_dirs", "phase3_start_and_verify_bench")


def test_phase_one_copies_runtimes_only_for_a_plain_mount_create(tmp_path):
    """Seeded and image creates get their runtimes from the image; pre-copying from the base image
    would version-mismatch the venv."""
    plain = _Harness(_config(tmp_path / "a"), tmp_path / "a")
    seeded = _Harness(_config(tmp_path / "b", apps_from="ghcr.io/fm/seed:v1"), tmp_path / "b")
    imaged = _Harness(_config(tmp_path / "c", runtime="image"), tmp_path / "c")

    for harness in (plain, seeded, imaged):
        harness.reraising_orchestrator(real=("_phase1_prepare_structure",)).create_bench()

    assert plain.events.only("create_compose_dirs") == ["create_compose_dirs(copy_runtimes=True)"]
    assert seeded.events.only("create_compose_dirs") == ["create_compose_dirs(copy_runtimes=False)"]
    assert imaged.events.only("create_compose_dirs") == ["create_compose_dirs(copy_runtimes=False)"]


def test_phase_one_pulls_a_base_image_only_when_it_is_not_already_local(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.config.base_image = "ghcr.io/fm/base:v2"
    harness.bench.docker_client.image_exists.return_value = False

    harness.reraising_orchestrator(real=("_phase1_prepare_structure",)).create_bench()

    assert harness.events.only("pull") == ["pull(ghcr.io/fm/base:v2)"]
    harness.events.before("pull(ghcr.io/fm/base:v2)", "create_compose_dirs")


def test_phase_one_skips_the_pull_when_the_base_image_is_present(tmp_path):
    """Presence is the daemon's answer for the whole reference, so a digest-pinned
    `base_image` (mount runtime accepts one) is recognised like any other."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.config.base_image = "ghcr.io/fm/base:v2"
    harness.bench.docker_client.image_exists.return_value = True

    harness.reraising_orchestrator(real=("_phase1_prepare_structure",)).create_bench()

    assert harness.events.has("pull") is False


def test_phase_one_pulls_a_base_image_the_daemon_cannot_resolve(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.config.base_image = "ghcr.io/fm/base:v2"
    harness.bench.docker_client.image_exists.return_value = False

    harness.reraising_orchestrator(real=("_phase1_prepare_structure",)).create_bench()

    assert harness.events.only("pull") == ["pull(ghcr.io/fm/base:v2)"]


# --------------------------------------------------------------------------- phase 2, for real


def test_phase_two_writes_the_common_config_and_supervisor_before_provisioning(tmp_path, monkeypatch):
    """Cloning and installing happen against a bench whose common_site_config.json and supervisor
    configs are already in place."""
    harness = _Harness(_config(tmp_path), tmp_path)
    monkeypatch.setattr(
        "frappe_manager.site_manager.modules.bench_orchestrator.provision",
        lambda *_a, **kw: harness.events.append(f"provision(use_run={kw['use_run']})"),
    )

    harness.reraising_orchestrator(real=("_phase2_initialize_bench",)).create_bench()

    harness.events.before("common_site_config", "setup_supervisor")
    harness.events.before("setup_supervisor", "provision(use_run=True)")
    harness.events.before("provision(use_run=True)", "phase3_start_and_verify_bench")


def test_phase_two_provisions_through_one_off_containers(tmp_path, monkeypatch):
    """`use_run=True` everywhere in phase 2: no persistent container exists yet."""
    harness = _Harness(_config(tmp_path), tmp_path)
    captured: dict = {}
    monkeypatch.setattr(
        "frappe_manager.site_manager.modules.bench_orchestrator.provision",
        lambda *args, **kwargs: captured.update(args=args, kwargs=kwargs),
    )

    harness.reraising_orchestrator(real=("_phase2_initialize_bench",)).create_bench()

    assert captured["kwargs"]["use_run"] is True
    assert captured["args"][1] == harness.config.apps_list
    assert harness.bench.supervisor.setup_supervisor.call_args.kwargs == {"force": True, "use_run": True}


# --------------------------------------------------------------------------- phase 3, for real


def test_phase_three_starts_the_containers_then_waits_then_verifies(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase3_start_and_verify_bench",)).create_bench()

    harness.events.before("compose_up", "wait_for_services")
    harness.events.before("wait_for_services", "compose_exec")
    harness.events.before("compose_exec", "phase4_create_site")


def test_the_redis_identity_check_runs_right_after_waiting_for_services(tmp_path):
    """Beside the readiness probe: it reuses the exact container connectivity that probe just
    proved, before the server-responding check that follows it."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase3_start_and_verify_bench",)).create_bench()

    harness.events.before("wait_for_services", "check_redis_identity")
    harness.events.before("check_redis_identity", "compose_exec")


def test_a_redis_identity_collision_fails_the_create_at_the_readiness_stage(tmp_path):
    """A SAME verdict raises from inside phase 3 and funnels into `_handle_creation_failure`
    exactly like any other readiness failure: phase 4 (site creation) never runs."""
    harness = _Harness(_config(tmp_path), tmp_path)
    collision = BenchOperationException(SITE, "redis cache and queue are the same live server")
    harness.bench.site_manager.check_redis_identity_collision.side_effect = collision
    orchestrator = harness.orchestrator(real=("_phase3_start_and_verify_bench",))

    orchestrator.create_bench()

    assert harness.events.has("phase4_create_site") is False
    orchestrator._handle_creation_failure.assert_called_once()
    assert orchestrator._handle_creation_failure.call_args[0][0] is collision

def test_phase_three_never_pulls_and_never_force_recreates(tmp_path):
    """Every image is local by now; a pull here would be a surprise network call mid-create."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase3_start_and_verify_bench",)).create_bench()

    kwargs = harness.bench.docker_client.compose.up.call_args.kwargs
    assert kwargs["pull"] == "never"
    assert kwargs["force_recreate"] is False
    assert kwargs["detach"] is True


def test_the_server_check_refuses_to_start_without_supervisord(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.supervisor.is_supervisord_running.return_value = False
    orchestrator = harness.orchestrator()

    with pytest.raises(Exception, match="Supervisord did not start"):
        orchestrator.verify_bench_server_responding()

    assert harness.events.has("compose_exec") is False


def test_an_image_bench_waits_far_longer_for_supervisord(tmp_path):
    """Its entrypoint prepares the baked workspace BEFORE supervisord starts, which is O(image
    contents): measured at 2m14s against the 30s that is ample for a mount bench, whose workspace
    is a bind mount with nothing to copy. One number for both failed every image create."""
    config = _config(tmp_path)
    config.runtime = BenchRuntime.image
    harness = _Harness(config, tmp_path)
    harness.bench.supervisor.is_supervisord_running.return_value = False

    with pytest.raises(Exception, match="Supervisord did not start"):
        harness.orchestrator().verify_bench_server_responding()

    mount_harness = _Harness(_config(tmp_path), tmp_path)
    mount_harness.bench.supervisor.is_supervisord_running.return_value = False
    with pytest.raises(Exception, match="Supervisord did not start"):
        mount_harness.orchestrator().verify_bench_server_responding()

    image_timeout = harness.bench.supervisor.is_supervisord_running.call_args.kwargs["timeout"]
    mount_timeout = mount_harness.bench.supervisor.is_supervisord_running.call_args.kwargs["timeout"]
    assert image_timeout > mount_timeout
    assert image_timeout >= 300


@pytest.mark.parametrize("status", ["200", "301", "302", "404"])
def test_the_server_check_accepts_any_answer_the_app_produced(tmp_path, status):
    """Phase 3 runs BEFORE the site exists, so 404 is the expected healthy answer; and on an
    existing bench whose home page is the desk, a logged-out `/` is a 301 to `/login`, which
    used to be rejected for 60s and reported as a bench that is not being served."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.docker_client.compose.exec.side_effect = lambda **_kw: SubprocessOutput(
        stdout=[status], stderr=[], combined=[status], exit_code=0
    )

    harness.orchestrator().verify_bench_server_responding()

    assert harness.bench.docker_client.compose.exec.call_count == 1


@pytest.mark.timeout(15)
@pytest.mark.parametrize("status", ["500", "502", "000"])
def test_the_server_check_still_rejects_a_collapsed_or_absent_server(tmp_path, status):
    """A 5xx is the process answering with its own collapse, and curl's 000 means nothing
    accepted the connection -- neither proves gunicorn is serving."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.docker_client.compose.exec.side_effect = lambda **_kw: SubprocessOutput(
        stdout=[status], stderr=[], combined=[status], exit_code=0
    )

    with pytest.raises(Exception, match="Bench server not responding"):
        harness.orchestrator().verify_bench_server_responding()


@pytest.mark.parametrize("status", ["200", "301", "302", "401", "404"])
def test_the_nginx_check_accepts_any_answer_the_chain_produced(tmp_path, status):
    """nginx answering at all proves it is up and resolved its upstream, which is the whole
    claim. A 301 is the ordinary reply for `/` on a bench whose home page is the desk, and
    rejecting it reported a serving site as one with nothing in front of it."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.docker_client.compose.exec.side_effect = lambda **_kw: SubprocessOutput(
        stdout=[status], stderr=[], combined=[status], exit_code=0
    )

    harness.orchestrator().verify_site_reachable_through_nginx()

    assert harness.bench.docker_client.compose.exec.call_count == 1


@pytest.mark.timeout(15)
@pytest.mark.parametrize("status", ["502", "503", "000"])
def test_the_nginx_check_rejects_a_proxy_with_nothing_behind_it(tmp_path, status):
    """502 is nginx with no upstream and 503 its own maintenance page: nginx is up either way,
    but the chain this verifies is not."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.docker_client.compose.exec.side_effect = lambda **_kw: SubprocessOutput(
        stdout=[status], stderr=[], combined=[status], exit_code=0
    )

    with pytest.raises(Exception, match="did not serve"):
        harness.orchestrator().verify_site_reachable_through_nginx()


def test_the_server_check_probe_is_bounded_so_a_wedged_daemon_fails_not_hangs(tmp_path):
    """A wedged docker daemon must fail this exec within `exec_timeout`, not hang the retry
    loop forever on a single attempt."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.docker_client.compose.exec.side_effect = lambda **_kw: SubprocessOutput(
        stdout=["200"], stderr=[], combined=["200"], exit_code=0
    )

    harness.orchestrator().verify_bench_server_responding()

    kwargs = harness.bench.docker_client.compose.exec.call_args.kwargs
    assert kwargs["exec_timeout"] == BENCH_SERVER_PROBE_EXEC_TIMEOUT_SECONDS


@pytest.mark.timeout(15)
def test_the_server_check_retries_thirty_times_before_giving_up(tmp_path):
    """A wrong status is retried, not accepted, and the final failure is raised rather than
    logged."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.docker_client.compose.exec.side_effect = lambda **_kw: SubprocessOutput(
        stdout=["502"], stderr=[], combined=["502"], exit_code=0
    )

    with pytest.raises(Exception, match="Bench server not responding"):
        harness.orchestrator().verify_bench_server_responding()

    assert harness.bench.docker_client.compose.exec.call_count == 30


@pytest.mark.timeout(15)
def test_the_server_check_survives_a_raising_exec(tmp_path):
    """An exec that throws is a retry, not a create failure."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.docker_client.compose.exec.side_effect = RuntimeError("container not up")

    with pytest.raises(Exception, match="Bench server not responding"):
        harness.orchestrator().verify_bench_server_responding()

    assert harness.bench.docker_client.compose.exec.call_count == 30


# --------------------------------------------------------------------------- the gate, for real


def test_the_gate_is_a_noop_for_a_bench_on_the_mariadb(tmp_path, monkeypatch):
    """No `[database]` entry: no probe, no per-site config file, and the create runs exactly the
    phases it has always run."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.stage_one_returns(monkeypatch, ABSENT)
    orchestrator = harness.reraising_orchestrator(real=("_external_database_gate",))

    orchestrator.create_bench()

    assert harness.probe_calls == []
    assert harness.written_site_configs == []
    assert orchestrator._external_flow is None


def test_the_gate_probes_before_phase_two_and_writes_the_site_file_after_deciding(tmp_path, monkeypatch):
    """The per-site `site_config.json` is the only per-site config source Frappe reads and TLS has
    no CLI flag, so it is written in the gate -- after the flow decision, and long before anything
    connects with it."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.stage_one_returns(monkeypatch, EMPTY)

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    harness.events.before("phase1_prepare_structure", "probe_stage_one")
    harness.events.before("probe_stage_one", "write_site_config")
    harness.events.before("write_site_config", "phase2_initialize_bench")


def test_the_site_file_is_written_before_new_site_runs(tmp_path, monkeypatch):
    """The bug this pins: a config file written after the thing that reads it. `new-site` and the
    direct `setup_database` call both read this file."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.stage_one_returns(monkeypatch, EMPTY)
    harness.stage_two_returns(monkeypatch, EMPTY)

    harness.reraising_orchestrator(real=("_external_database_gate", "_phase4_create_site")).create_bench()

    harness.events.before("write_site_config", "new-site")


def test_the_gate_marks_the_provisioning_path_in_the_site_file(tmp_path, monkeypatch):
    """`rds_db` only goes in on the provisioning path: `grant_all_privileges` is the one thing in
    Frappe that reads it, and only `setup_database` reaches it."""
    provisioning = _Harness(_config(tmp_path / "a", external=True), tmp_path / "a")
    provisioning.config.db_admin_user = ADMIN_USER
    provisioning.config.db_admin_password = ADMIN_PASSWORD
    provisioning.config.db_password_generated = True
    provisioning.stage_one_returns(monkeypatch, ABSENT)
    provisioning.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    adopting = _Harness(_config(tmp_path / "b", external=True), tmp_path / "b")
    adopting.stage_one_returns(monkeypatch, EMPTY)
    adopting.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    assert provisioning.written_site_configs[0]["rds_db"] == 1
    assert "rds_db" not in adopting.written_site_configs[0]
    assert adopting.written_site_configs[0]["db_name"] == SCHEMA


def test_an_external_db_provision_create_sets_no_default_site_before_phase_four(tmp_path, monkeypatch):
    """The live-run finding, pinned cheaply with the mocked pipeline (no real database needed).

    A provision create writes `sites/<site>/site_config.json` with real credentials in the gate,
    between phase 1 and phase 2, but the schema behind it has no tables until `new-site` runs in
    phase 4. Setting `default_site` any earlier makes phase 3's Host-less probe stop 404ing and
    route into a real `frappe.init()` against that half-provisioned site instead -- measured on a
    live server as an `AttributeError: is_ajax` crash, a 500 on every retry, and a phase-3 timeout
    before `new-site` is ever reached. Local-database mount creates are not at risk (no
    `site_config.json` exists before phase 4 there either) and neither is attach (its schema
    already holds real tables); this pins only the flow that is genuinely fragile.
    """
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    harness.stage_one_returns(monkeypatch, ABSENT)

    harness.reraising_orchestrator(real=("_phase1_prepare_structure", "_external_database_gate")).create_bench()

    assert not [c for c in harness.bench.set_common_bench_config.call_args_list if "default_site" in c[0][0]]


def test_the_gate_withholds_a_password_fm_minted_itself_from_the_probe(tmp_path, monkeypatch):
    """Only a password the OPERATOR supplied can be authenticated. Offering fm's own generated one
    would fail the credentials check and suppress the refusal that catches a pre-existing login."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_password_generated = True
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    harness.stage_one_returns(monkeypatch, ABSENT)

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    assert harness.probe_calls[0]["site_password"] is None
    assert harness.probe_calls[0]["admin_user"] == ADMIN_USER
    assert harness.probe_calls[0]["attach"] is False
    assert harness.probe_calls[0]["schema"] == SCHEMA
    assert harness.probe_calls[0]["bench_apps"] == ("erpnext",)


def test_an_operator_supplied_password_is_handed_to_the_probe(tmp_path, monkeypatch):
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.stage_one_returns(monkeypatch, EMPTY)

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    assert harness.probe_calls[0]["site_password"] == SITE_PASSWORD


def test_the_gate_installs_the_ca_before_it_probes(tmp_path, monkeypatch):
    """TLS has to be in place for the probe itself, and the probe is told where the CA landed."""
    ca_file = tmp_path / "rds-ca.pem"
    ca_file.write_text("-----BEGIN CERTIFICATE-----\n")
    harness = _Harness(_config(tmp_path, external=True, ca=str(ca_file)), tmp_path)
    installs: list = []
    monkeypatch.setattr(
        db_tls,
        "install_site_ca",
        lambda path, site, ca: installs.append((path, site, ca)) or harness.events.append("install_site_ca"),
    )
    harness.stage_one_returns(monkeypatch, EMPTY)

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    assert installs == [(harness.root, SITE, Path(str(ca_file)))]
    harness.events.before("install_site_ca", "probe_stage_one")
    assert harness.probe_calls[0]["mysql_home"] == db_tls.site_mysql_home(SITE)


def test_without_a_ca_no_mysql_home_is_passed(tmp_path, monkeypatch):
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.stage_one_returns(monkeypatch, EMPTY)

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    assert harness.probe_calls[0]["mysql_home"] is None


def test_a_refused_preflight_stops_before_the_site_file_is_written(tmp_path, monkeypatch):
    """A non-empty, non-Frappe schema without `--attach-existing-site`: `decide_flow` refuses and
    the gate raises. Nothing has been written yet, which is the point of probing here."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.stage_one_returns(monkeypatch, {"exists": True, "table_count": 7})
    orchestrator = harness.reraising_orchestrator(real=("_external_database_gate",))

    with pytest.raises(BenchOperationException, match="will not create a site in a"):
        orchestrator.create_bench()

    assert harness.written_site_configs == []
    assert harness.events.has("phase2_initialize_bench") is False
    assert orchestrator._external_flow is None


def test_the_gate_reports_every_check_by_severity(tmp_path, monkeypatch):
    """One pass/fail verdict hides which of a dozen separately actionable things is wrong, so each
    check is printed on its own line and failures go to the error channel."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    checks = (
        db_probe.ProbeCheck(db_probe.CHECK_CONNECT, db_probe.CheckStatus.ok, "connected"),
        db_probe.ProbeCheck(db_probe.CHECK_TLS_IN_FORCE, db_probe.CheckStatus.warn, "plaintext"),
        db_probe.ProbeCheck(db_probe.CHECK_CHARACTER_SET, db_probe.CheckStatus.fail, "latin1"),
    )
    harness.stage_one_returns(monkeypatch, {"exists": True, "table_count": 0, "checks": checks})
    orchestrator = harness.reraising_orchestrator(real=("_external_database_gate",))

    with pytest.raises(BenchOperationException, match="preflight refused"):
        orchestrator.create_bench()

    assert f"{db_probe.CHECK_CHARACTER_SET}: latin1" in str(harness.output.display_error.call_args_list)
    assert f"{db_probe.CHECK_TLS_IN_FORCE}: plaintext" in str(harness.output.warning.call_args_list)
    assert f"{db_probe.CHECK_CONNECT}: connected" in str(harness.output.info.call_args_list)


def test_a_database_entry_that_vanishes_mid_create_is_an_operation_failure(tmp_path):
    """`_external_database` is only called once the gate ran, so a missing entry here means the
    config changed under the create rather than a bench on the global db."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator()

    with pytest.raises(BenchOperationException, match="went missing mid-create"):
        orchestrator._external_database()


# --------------------------------------------------------------------------- the probe runner


def test_stage_one_runs_through_a_throwaway_container_on_the_benchs_own_networks(tmp_path):
    """`compose run --rm` on the `frappe` service, which is what puts the probe on the bench's real
    networks before any container is up."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    orchestrator = harness.orchestrator()

    orchestrator._probe_runner(use_run=True)("mariadb -e 'SELECT 1'")

    kwargs = harness.compose_run_kwargs[0]
    assert kwargs["service"] == "frappe"
    assert kwargs["rm"] is True
    assert kwargs["entrypoint"] == "/exec-entrypoint.sh"
    assert kwargs["stream"] is False
    assert "export PATH=/workspace/frappe-bench/env/bin:$PATH" in kwargs["command"]
    assert "SELECT 1" in kwargs["command"]
    assert harness.compose_exec_kwargs == []


def test_stage_two_runs_in_the_container_that_is_already_up(tmp_path):
    """By phase 4 the containers are running, so an exec is both cheaper and closer to how the
    site itself connects -- as the container user, from the bench directory."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    orchestrator = harness.orchestrator()

    orchestrator._probe_runner(use_run=False)("python -c 'import pymysql'")

    kwargs = harness.compose_exec_kwargs[0]
    assert kwargs["service"] == "frappe"
    assert kwargs["user"] == "frappe"
    assert kwargs["workdir"] == "/workspace/frappe-bench"
    assert harness.compose_run_kwargs == []


def test_the_probe_command_survives_its_own_quotes(tmp_path):
    """Both `compose.run` and `compose.exec` shlex-split what they are handed and every probe
    command carries quotes of its own, so the payload is quoted as a single argument."""
    import shlex

    harness = _Harness(_config(tmp_path, external=True), tmp_path)

    harness.orchestrator()._probe_runner(use_run=True)("mariadb -e \"SELECT 'a b'\"")

    argv = shlex.split(harness.compose_run_kwargs[0]["command"])
    assert argv[:2] == ["/bin/bash", "-c"]
    assert argv[2].endswith("mariadb -e \"SELECT 'a b'\"")
    assert len(argv) == 3


def test_a_failing_probe_command_answers_with_its_output_not_an_exception(tmp_path):
    """The client's own `ERROR <code>` line is where the whole diagnosis lives, and `db_probe`
    parses it, so a non-zero exit is handed back as text."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    output = SubprocessOutput(
        stdout=[],
        stderr=[],
        combined=[" Container app-frappe-run-1 Creating", "ERROR 1045 (28000): Access denied"],
        exit_code=1,
    )
    harness.bench.docker_client.compose.run.side_effect = DockerException(["docker", "compose", "run"], output)

    reply = harness.orchestrator()._probe_runner(use_run=True)("mariadb -e 'SELECT 1'")

    assert reply == "ERROR 1045 (28000): Access denied"


def test_an_exception_without_captured_output_falls_back_to_its_message(tmp_path):
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.bench.docker_client.compose.run.side_effect = DockerException(
        ["docker", "compose", "run"], SubprocessOutput(stdout=[], stderr=[], combined=[], exit_code=1)
    )

    reply = harness.orchestrator()._probe_runner(use_run=True)("mariadb -e 'SELECT 1'")

    assert reply == ""


def test_compose_lifecycle_narration_never_reaches_the_probe(tmp_path):
    """The probe parses the FIRST line positionally, so a lifecycle line would be read as the
    query result: a schema that exists gets reported absent."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.bench.docker_client.compose.run.side_effect = lambda **_kw: SubprocessOutput(
        stdout=[],
        stderr=[],
        combined=[" Container app-frappe-run-1 Creating", "Network app_default  Created", "app_prod"],
        exit_code=0,
    )

    reply = harness.orchestrator()._probe_runner(use_run=True)("mariadb -e 'SHOW DATABASES'")

    assert reply == "app_prod"


# --------------------------------------------------------------------------- phase 4 + provisioning


def test_provisioning_happens_in_phase_four_after_a_fresh_recheck(tmp_path, monkeypatch):
    """Provisioning is deliberately NOT done at probe time: phases 2 and 3 take minutes and a
    failure in either would strand a schema fm cannot clean up on a later run. The cost is a stale
    verdict, so it is re-taken immediately before the write."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_password_generated = True
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    harness.stage_one_returns(monkeypatch, ABSENT)

    harness.reraising_orchestrator(
        real=(
            "_external_database_gate",
            "_phase4_create_site",
            "_recheck_external_schema",
            "_provision_external_schema",
        )
    ).create_bench()

    assert harness.events.only("probe_stage_one", "provision_external_schema", "new-site") == [
        "probe_stage_one",
        "probe_stage_one",
        f"provision_external_schema(admin_user={ADMIN_USER},site={SITE})",
        "new-site",
    ]
    harness.events.before("phase3_start_and_verify_bench", "provision_external_schema")


def test_the_recheck_uses_stage_one_while_provisioning_because_the_login_does_not_exist_yet(tmp_path, monkeypatch):
    """On the provisioning path the site login is not on the server yet, so the re-check re-runs
    stage one with the admin credentials rather than stage two's pymysql connection."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_password_generated = True
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    harness.stage_one_returns(monkeypatch, ABSENT)
    harness.stage_two_returns(monkeypatch, ABSENT)

    harness.reraising_orchestrator(
        real=(
            "_external_database_gate",
            "_phase4_create_site",
            "_recheck_external_schema",
            "_provision_external_schema",
        )
    ).create_bench()

    assert harness.stage_two_calls == []
    assert len(harness.probe_calls) == 2
    assert harness.probe_calls[1]["admin_user"] == ADMIN_USER
    assert "site_password" not in harness.probe_calls[1]


def test_the_recheck_uses_stage_two_when_adopting_an_empty_schema(tmp_path, monkeypatch):
    """The site login already exists there, so the re-check runs the exact driver and config the
    site itself will use: pymysql out of the bench venv, reading the site file."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.stage_one_returns(monkeypatch, EMPTY)
    harness.stage_two_returns(monkeypatch, EMPTY)

    harness.reraising_orchestrator(
        real=("_external_database_gate", "_phase4_create_site", "_recheck_external_schema")
    ).create_bench()

    assert harness.stage_two_calls == [{"site": SITE, "schema": SCHEMA}]
    assert len(harness.probe_calls) == 1
    assert harness.events.has("provision_external_schema") is False


def test_the_recheck_stops_the_create_when_the_schema_changed_under_it(tmp_path, monkeypatch):
    """Empty at probe time, populated by phase 4: this is the check standing between `--force` and
    someone's data, so it refuses instead of proceeding on the stale verdict."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.stage_one_returns(monkeypatch, EMPTY)
    harness.stage_two_returns(monkeypatch, {"exists": True, "table_count": 412, "is_frappe": True})

    orchestrator = harness.reraising_orchestrator(
        real=("_external_database_gate", "_phase4_create_site", "_recheck_external_schema")
    )
    with pytest.raises(BenchOperationException, match="no longer what the preflight found"):
        orchestrator.create_bench()

    assert harness.events.has("new-site") is False


def test_a_recheck_that_now_wants_a_different_flow_is_also_a_refusal(tmp_path, monkeypatch):
    """The schema fm was about to create appeared in between. Same refusal: the flow no longer
    matches the one the create was planned around."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_password_generated = True
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    harness.stage_one_returns(monkeypatch, ABSENT, EMPTY)

    orchestrator = harness.reraising_orchestrator(
        real=(
            "_external_database_gate",
            "_phase4_create_site",
            "_recheck_external_schema",
            "_provision_external_schema",
        )
    )
    with pytest.raises(BenchOperationException, match="no longer what the preflight found"):
        orchestrator.create_bench()

    assert harness.events.has("provision_external_schema") is False
    assert harness.events.has("new-site") is False


def test_provisioning_without_admin_credentials_refuses_with_the_flags_to_pass(tmp_path, monkeypatch):
    """An absent schema and only `--db-password`: fm has nothing to create the schema with, and it
    says so before touching the server."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.stage_one_returns(monkeypatch, ABSENT)

    orchestrator = harness.reraising_orchestrator(
        real=(
            "_external_database_gate",
            "_phase4_create_site",
            "_recheck_external_schema",
            "_provision_external_schema",
        )
    )
    with pytest.raises(BenchOperationException, match="--db-admin-user together with --db-admin-password"):
        orchestrator.create_bench()

    assert harness.events.has("provision_external_schema") is False
    assert harness.events.has("new-site") is False


def test_only_a_completed_provision_is_remembered_as_undoable(tmp_path, monkeypatch):
    """`_provisioned` is what a later failure offers to drop, so it is set AFTER the provisioning
    call returns -- never before it, and never on the adopt path."""
    provisioned = _Harness(_config(tmp_path / "a", external=True), tmp_path / "a")
    provisioned.config.db_password_generated = True
    provisioned.config.db_admin_user = ADMIN_USER
    provisioned.config.db_admin_password = ADMIN_PASSWORD
    provisioned.stage_one_returns(monkeypatch, ABSENT)
    orchestrator = provisioned.reraising_orchestrator(
        real=(
            "_external_database_gate",
            "_phase4_create_site",
            "_recheck_external_schema",
            "_provision_external_schema",
        )
    )
    orchestrator.create_bench()
    assert orchestrator._provisioned is not None
    assert orchestrator._provisioned.name == SCHEMA

    adopted = _Harness(_config(tmp_path / "b", external=True), tmp_path / "b")
    adopted.stage_one_returns(monkeypatch, EMPTY)
    adopted.stage_two_returns(monkeypatch, EMPTY)
    adopting = adopted.reraising_orchestrator(
        real=(
            "_external_database_gate",
            "_phase4_create_site",
            "_recheck_external_schema",
            "_provision_external_schema",
        )
    )
    adopting.create_bench()
    assert adopting._provisioned is None


def test_a_failed_provisioning_call_leaves_nothing_to_offer(tmp_path, monkeypatch):
    """The exception propagates and `_provisioned` stays None: fm cannot name a schema it does not
    know it created."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_password_generated = True
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    harness.stage_one_returns(monkeypatch, ABSENT)
    harness.bench.site_manager.provision_external_schema.side_effect = RuntimeError("setup_database blew up")

    orchestrator = harness.reraising_orchestrator(
        real=(
            "_external_database_gate",
            "_phase4_create_site",
            "_recheck_external_schema",
            "_provision_external_schema",
        )
    )
    with pytest.raises(RuntimeError, match="setup_database blew up"):
        orchestrator.create_bench()

    assert orchestrator._provisioned is None
    assert harness.events.has("new-site") is False


def test_a_mariadb_create_neither_rechecks_nor_provisions(tmp_path):
    """With no external flow decided, phase 4 goes straight to `new-site`."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase4_create_site",)).create_bench()

    assert harness.events.only("recheck_external_schema", "provision_external_schema", "new-site") == [
        "new-site"
    ]


def test_phase_four_writes_the_admin_password_and_syncs_after_creating_the_site(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase4_create_site",)).create_bench()

    harness.events.before("new-site", "set_bench_site_config")
    harness.events.before("set_bench_site_config", "sync_bench_config_configuration")
    # The write names the site it is for: `set_bench_site_config` no longer assumes the
    # bench's primary, because a bench holds N sites and each has its own site_config.json.
    site, config = harness.bench.set_bench_site_config.call_args[0]
    assert site == SITE
    assert "admin_password" in config


# --------------------------------------------------------------------------- attach


@pytest.fixture
def attach_harness(monkeypatch, tmp_path):
    """A create that the gate decides is an attach: `--attach-existing-site` and a schema that
    already holds a Frappe site. `decide_flow` is the real one."""

    def build(**config_kwargs) -> _Harness:
        harness = _Harness(_config(tmp_path, external=True, **config_kwargs), tmp_path)
        harness.config.attach_existing_site = True
        harness.stage_one_returns(monkeypatch, FRAPPE_SITE)
        return harness

    return build


def _common_config_writes(harness) -> dict:
    written: dict = {}
    for call in harness.bench.set_common_bench_config.call_args_list:
        written.update(call.args[0] if call.args else call.kwargs.get("config", {}))
    return written


def test_attach_claims_the_bench_default_when_there_is_none(attach_harness, monkeypatch):
    """A bench's first site must be its default or every `bench` command without --site breaks."""
    harness = attach_harness()
    monkeypatch.setattr("frappe_manager.site_manager.modules.bench_orchestrator.read_default_site", lambda _root: None)

    harness.orchestrator(real=("_attach_existing_site",))._attach_existing_site()

    assert _common_config_writes(harness).get("default_site") == harness.bench.site_name


def test_attach_leaves_an_existing_default_alone(attach_harness, monkeypatch):
    """Attach wrote `default_site` unconditionally, so attaching a site to a bench already serving
    others silently repointed the bench at the one just attached. Every other way of adding a site
    passes `set_default=False`; `--default-site` is how an operator asks for the promotion."""
    harness = attach_harness()
    monkeypatch.setattr("frappe_manager.site_manager.modules.bench_orchestrator.read_default_site", lambda _root: "first.localhost")

    harness.orchestrator(real=("_attach_existing_site",))._attach_existing_site()

    assert "default_site" not in _common_config_writes(harness)


def test_attach_claims_the_default_when_the_operator_asks(attach_harness, monkeypatch):
    harness = attach_harness()
    harness.config.set_default_site = True
    monkeypatch.setattr("frappe_manager.site_manager.modules.bench_orchestrator.read_default_site", lambda _root: "first.localhost")

    harness.orchestrator(real=("_attach_existing_site",))._attach_existing_site()

    assert _common_config_writes(harness).get("default_site") == harness.bench.site_name


def test_attach_turns_migrate_off_with_the_decision_not_after_the_pipeline(attach_harness):
    """A create that dies in a later phase still leaves the bench directory and its `[database]`
    entry on disk. Writing this flag last produced exactly the bench it exists to protect:
    attached to someone's data with migrate still on. So it lands in the gate, before phase 2."""
    harness = attach_harness()

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    harness.events.before("save_bench_config(migrate=False)", "phase2_initialize_bench")
    harness.events.before("save_bench_config(migrate=False)", "phase3_start_and_verify_bench")
    harness.events.before("save_bench_config(migrate=False)", "phase5_finalize")
    assert harness.saved_switch[0] is False


def test_attach_writes_migrate_false_even_when_phase_five_kills_the_create(attach_harness):
    """The measured failure: the flag is already on disk by the time a later phase fails."""
    harness = attach_harness()
    orchestrator = harness.orchestrator(real=("_external_database_gate",))

    def _die(*_a, **_k):
        harness.events.append("phase5_finalize")
        raise RuntimeError("boom")

    orchestrator._phase5_finalize = MagicMock(side_effect=_die)

    orchestrator.create_bench()

    assert harness.saved_switch[0] is False
    harness.events.before("save_bench_config(migrate=False)", "phase5_finalize")
    orchestrator._handle_creation_failure.assert_called_once()


def test_attach_creates_a_switch_section_when_the_config_has_none(attach_harness):
    harness = attach_harness()
    assert harness.config.switch is None

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    assert harness.config.switch is not None
    assert harness.config.switch.migrate is False


def test_attach_only_flips_migrate_and_leaves_the_rest_of_switch_alone(attach_harness):
    """An existing `[switch]` section is edited, not replaced: the other settings are the
    operator's."""
    harness = attach_harness()
    harness.config.switch = SwitchConfig(migrate=True, migrate_timeout=900)

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    assert harness.config.switch.migrate is False
    assert harness.config.switch.migrate_timeout == 900


def test_attach_preserves_a_stray_key_and_the_operators_other_switch_settings(attach_harness, tmp_path):
    """SwitchConfig is extra="allow": a stray key already retained on a loaded [switch] table,
    and every field the operator actually set (not just the one the previous test names), must
    survive the migrate=False flip written here. Proves the else branch really edits the SAME
    loaded instance rather than reconstructing a fresh SwitchConfig() over it -- the
    reconstruction hazard `SwitchConfig(migrate=False)` above is reached only when `switch` was
    None, i.e. there was nothing to lose. Real disk round trip, not just the in-memory object:
    `save_bench_config` is rewired to the real `export_to_toml`/`import_from_toml` cycle so a
    prune in `toml_document.apply` would show up here too."""
    harness = attach_harness()
    harness.config.switch = SwitchConfig(
        migrate=True, migrate_timeout=900, backup_db=False, pinned_by_ops="do-not-touch"
    )
    path = tmp_path / "bench_config.toml"
    harness.bench.save_bench_config.side_effect = lambda *_a, **_k: harness.config.export_to_toml(path)

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    reloaded = BenchConfig.import_from_toml(path)
    assert reloaded.switch.migrate is False
    assert reloaded.switch.migrate_timeout == 900
    assert reloaded.switch.backup_db is False
    assert reloaded.switch.model_extra == {"pinned_by_ops": "do-not-touch"}


def test_attach_phase_four_builds_only_the_directories(attach_harness):
    """A Frappe site is a directory plus a database, and the database is already there. No
    `new-site` in any form, no re-check, and no `admin_password` recorded -- fm did not set this
    site's Administrator password."""
    harness = attach_harness()

    harness.reraising_orchestrator(
        real=("_external_database_gate", "_phase4_create_site", "_recheck_external_schema", "_attach_existing_site")
    ).create_bench()

    assert harness.events.only("create_site_dirs", "new-site", "probe_stage_two", "set_bench_site_config") == [
        "create_site_dirs"
    ]
    harness.events.before("create_site_dirs", "sync_bench_config_configuration")


def test_attach_writes_default_site_to_a_real_common_site_config(attach_harness):
    """Every other path gets `default_site` for free from `create_bench_site`'s own `bench use
    <site>`, run right after `new-site` (bench_site.py's `set_default` block). Attach never
    calls `create_bench_site` at all -- that is the one thing it must never run -- so nothing
    else records which site this bench serves, and phase 5's `is_bench_created` would have no
    site to route an unqualified request to without this.

    Bound to the REAL `Bench.set_common_bench_config` against a real temp file rather than the
    `MagicMock` stub, which "succeeds" whether or not a file backs it -- exactly the shape of bug
    that let a previous, now-removed attempt at this (seeded in phase 1) hide for so long. This
    proves the key actually reaches disk, not just that a mock recorded a call.
    """
    harness = attach_harness()
    common_site_config = harness.sites_dir / "common_site_config.json"
    common_site_config.parent.mkdir(parents=True, exist_ok=True)
    common_site_config.write_text("{}")  # already exists by phase 4: create_compose_dirs and phase 2 both ran first
    harness.bench.set_common_bench_config.side_effect = lambda config: Bench.set_common_bench_config(
        harness.bench, config
    )

    harness.reraising_orchestrator(
        real=("_external_database_gate", "_phase4_create_site", "_recheck_external_schema", "_attach_existing_site")
    ).create_bench()

    assert json.loads(common_site_config.read_text())["default_site"] == SITE


def test_attach_still_calls_is_bench_created_unlike_bench_only(attach_harness):
    """`_phase5_finalize` skips the web check only for `bench_only` (`self._phase5_finalize()`
    with no argument defaults it to False), and attach is not that: `_run_creation` calls it the
    same way every full create does. An attached bench that fails to serve must still fail the
    create instead of reporting success on a bench nothing ever verified."""
    harness = attach_harness()
    harness.bench.is_bench_created.return_value = False

    orchestrator = harness.orchestrator(
        real=(
            "_external_database_gate",
            "_phase4_create_site",
            "_recheck_external_schema",
            "_attach_existing_site",
            "_phase5_finalize",
        )
    )
    orchestrator.create_bench()

    assert harness.bench.is_bench_created.called is True
    orchestrator._handle_creation_failure.assert_called_once()
    assert "inactive or unresponsive" in str(orchestrator._handle_creation_failure.call_args[0][0])


def test_attach_skips_phase_six_and_calls_that_a_success(attach_harness):
    """Both `install-app` and `migrate` write to the database, which is the one thing attach
    promises not to do. Nothing ran, so nothing failed: the bench is complete and is described
    rather than offered for removal."""
    harness = attach_harness()

    harness.reraising_orchestrator(real=("_external_database_gate", "_skip_phase6_for_attach")).create_bench()

    assert harness.events.has("phase6_install_apps") is False
    assert harness.events.has("install_apps_to_site") is False
    assert harness.events.has("remove_bench") is False
    assert harness.events.has("info") is True


def test_the_phase_six_skip_tells_the_operator_how_to_migrate_by_hand(tmp_path):
    """Reconciling the schema against this bench's apps is the operator's call to make, so the
    skip hands over the exact two commands and returns success."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    orchestrator = harness.orchestrator(real=("_skip_phase6_for_attach",))

    assert orchestrator._skip_phase6_for_attach() is True

    printed = " ".join(str(call) for call in harness.output.print.call_args_list)
    assert f"fmx shell {SITE}" in printed
    assert f"bench --site {SITE} migrate" in printed
    assert harness.events.has("install_apps_to_site") is False


def test_attach_warns_about_a_missing_encryption_key_without_refusing(attach_harness):
    """Attach writes nothing, so everything here is recoverable afterwards and a create has no
    business second-guessing the operator about it."""
    harness = attach_harness()

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    warned = " ".join(str(call) for call in harness.output.warning.call_args_list)
    assert "no encryption key provided" in warned
    assert harness.events.has("phase2_initialize_bench") is True


def test_a_supplied_encryption_key_silences_that_warning(attach_harness):
    harness = attach_harness()
    harness.config.encryption_key = "kEyOfSomeSort"

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    warned = " ".join(str(call) for call in harness.output.warning.call_args_list)
    assert "no encryption key provided" not in warned


def test_attach_warns_when_another_bench_already_points_at_the_schema(attach_harness, monkeypatch, tmp_path):
    """Frappe prefixes its redis keys with db_name and not with the site name, so two benches on
    one schema share cache keys."""
    harness = attach_harness()
    benches = tmp_path / "fm-benches"
    for name, data in (
        ("other.example.com", f'{{"db_name": "{SCHEMA}", "db_host": "{DB_HOST}"}}'),
        ("unrelated.example.com", '{"db_name": "other_db", "db_host": "elsewhere"}'),
        ("broken.example.com", "{not json"),
    ):
        site_dir = benches / name / "workspace" / "frappe-bench" / "sites" / name
        site_dir.mkdir(parents=True)
        (site_dir / "site_config.json").write_text(data)
    monkeypatch.setattr("frappe_manager.CLI_BENCHES_DIRECTORY", benches)

    harness.reraising_orchestrator(real=("_external_database_gate",)).create_bench()

    warned = " ".join(str(call) for call in harness.output.warning.call_args_list)
    assert f"bench other.example.com already points at {SCHEMA}" in warned
    assert "unrelated.example.com already points" not in warned
    assert "broken.example.com already points" not in warned


def test_the_bench_being_created_is_not_reported_as_sharing_with_itself(tmp_path, monkeypatch):
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    benches = tmp_path / "fm-benches"
    site_dir = benches / SITE / "workspace" / "frappe-bench" / "sites" / SITE
    site_dir.mkdir(parents=True)
    (site_dir / "site_config.json").write_text(f'{{"db_name": "{SCHEMA}", "db_host": "{DB_HOST}"}}')
    monkeypatch.setattr("frappe_manager.CLI_BENCHES_DIRECTORY", benches)
    orchestrator = harness.orchestrator()

    database = harness.config.get_database_config(SITE)
    assert orchestrator._benches_sharing_schema(database) == []


def test_no_bench_directory_at_all_is_not_an_error(tmp_path, monkeypatch):
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    monkeypatch.setattr("frappe_manager.CLI_BENCHES_DIRECTORY", tmp_path / "nope")
    orchestrator = harness.orchestrator()

    assert orchestrator._benches_sharing_schema(harness.config.get_database_config(SITE)) == []


# --------------------------------------------------------------------------- the image runtime path


def test_the_image_path_copies_apps_txt_without_pre_creating_a_site_directory(tmp_path, monkeypatch):
    """`sites/` is a whole-directory bind now (compose_shape.data_binds), so there is no
    per-site bind to birth: `_create_image_bench` copies the image's apps.txt but never
    touches `sites/<site>` itself -- `new-site` (phase 4) is the only thing that creates it."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    transport = _fake_image_transport(monkeypatch)

    harness.reraising_orchestrator(real=("_create_image_bench",)).create_bench()

    assert transport == ["fetch_image", "host_run_cp(site_dir_exists=False)"]
    assert (harness.sites_dir / SITE).is_dir() is False
    harness.events.before("external_database_gate", "phase3_start_and_verify_bench(site_dir_exists=False)")


def test_the_image_path_runs_the_gate_after_fetching_the_image_and_before_any_container(tmp_path, monkeypatch):
    """There is no phase 2 here, and the probe goes through `compose run --rm` on the app image,
    so the gate is placed at the first point this path can run a container at all -- still ahead
    of the containers, the site and every write."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    transport = _fake_image_transport(monkeypatch)

    harness.reraising_orchestrator(real=("_create_image_bench",)).create_bench()

    assert list(harness.events) == [
        "check_images",
        "phase1_prepare_structure",
        "common_site_config",
        "setup_supervisor",
        "external_database_gate",
        "phase3_start_and_verify_bench(site_dir_exists=False)",
        # Same B24 early record as the mount-runtime pipeline, before `new-site` runs.
        "save_bench_config(migrate=None)",
        "phase4_create_site",
        "phase6_install_apps",
        "phase5_finalize",
        "workers_up",
        "info",
    ]
    assert transport[0] == "fetch_image"


def test_the_image_paths_app_set_comes_from_the_baked_apps_txt(tmp_path, monkeypatch):
    """`apps_list` is replaced by the image's own apps before the gate runs, so the attach parity
    check compares against the baked set."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    _fake_image_transport(monkeypatch, apps="frappe\nerpnext\nhrms\n\n")

    harness.reraising_orchestrator(real=("_create_image_bench",)).create_bench()

    assert [app.name for app in harness.config.apps_list] == ["frappe", "erpnext", "hrms"]


def test_the_image_path_reports_how_many_apps_it_found_and_names_them(tmp_path, monkeypatch):
    """B8: the mount path already said this between phase 1 and phase 2; an image-runtime create
    said nothing, so "which apps is this bench actually serving?" had no answer afterwards."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    _fake_image_transport(monkeypatch, apps="frappe\nerpnext\nhrms\n\n")

    harness.reraising_orchestrator(real=("_create_image_bench",)).create_bench()

    printed = " ".join(str(call) for call in harness.output.print.call_args_list)
    assert "Found 3 app(s)" in printed
    assert "frappe, erpnext, hrms" in printed


def test_the_image_path_brings_up_workers_without_starting_them_in_phase_five(tmp_path, monkeypatch):
    """Phase 5 generates the workers compose image-shaped but does not start it; the image path
    brings it up itself once the apps are in."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    _fake_image_transport(monkeypatch)

    harness.reraising_orchestrator(real=("_create_image_bench", "_phase5_finalize")).create_bench()

    assert harness.events.only("sync_workers_compose") == ["sync_workers_compose(start=False)"]
    harness.events.before("sync_workers_compose(start=False)", "workers_up")


def test_a_mount_create_starts_its_workers_from_phase_five(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase5_finalize",)).create_bench()

    assert harness.events.only("sync_workers_compose") == ["sync_workers_compose(start=True)"]
    assert harness.events.has("workers_up") is False


def test_a_failed_image_create_offers_to_remove_the_bench(tmp_path, monkeypatch):
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    _fake_image_transport(monkeypatch)
    orchestrator = harness.reraising_orchestrator(real=("_create_image_bench",))
    orchestrator._phase6_install_apps = harness.events.hook("phase6_install_apps", result=False)

    with pytest.raises(BenchException):
        orchestrator.create_bench()

    assert harness.events.only("remove_bench", "info") == ["remove_bench"]


def test_a_kept_image_bench_is_described_instead(tmp_path, monkeypatch):
    """Declining the removal leaves the bench, so it gets described like any other."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    harness.remove_status = False
    _fake_image_transport(monkeypatch)
    orchestrator = harness.reraising_orchestrator(real=("_create_image_bench",))
    orchestrator._phase6_install_apps = harness.events.hook("phase6_install_apps", result=False)

    with pytest.raises(BenchException):
        orchestrator.create_bench()

    harness.events.before("remove_bench", "info")


def test_an_image_bench_only_create_fetches_the_image_but_stops_before_the_site(tmp_path, monkeypatch):
    """Image runtime has no clone or venv to build, but there IS an image to fetch and containers
    to bring up, so bench-only still runs them. The external-database gate, phase 4 and phase 6
    are all site-scoped and skipped."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    transport = _fake_image_transport(monkeypatch)

    harness.reraising_orchestrator(real=("_create_image_bench",)).create_bench(bench_only=True)

    assert transport == ["fetch_image", "host_run_cp(site_dir_exists=False)"]
    assert list(harness.events) == [
        "check_images",
        "phase1_prepare_structure",
        "common_site_config",
        "setup_supervisor",
        "phase3_start_and_verify_bench(site_dir_exists=False)",
        "phase5_finalize",
        "workers_up",
        "report_bench_only_created",
    ]
    assert (harness.sites_dir / SITE).is_dir() is False


# --------------------------------------------------------------------------- phase 2, seeded


def test_the_seeded_phase_two_materializes_before_it_writes_any_config(tmp_path, monkeypatch):
    """No clone, no dependency install, no asset build: the image already carries all of it at the
    paths the mount bind exposes. The workspace is materialized first, and the host-side config and
    supervisor are written onto it afterwards."""
    harness = _Harness(_config(tmp_path, apps_from="ghcr.io/fm/seed:v1"), tmp_path)
    transport = _fake_image_transport(monkeypatch)
    monkeypatch.setattr(
        "frappe_manager.site_manager.modules.bench_orchestrator.provision",
        lambda *_a, **_k: harness.events.append("provision"),
    )

    harness.reraising_orchestrator(real=("_phase2_seed_from_image",)).create_bench()

    assert transport == ["fetch_image", "materialize_workspace", "host_run_cp(site_dir_exists=False)"]
    assert harness.events.has("provision") is False
    harness.events.before("common_site_config", "setup_supervisor")
    harness.events.before("setup_supervisor", "phase3_start_and_verify_bench")


def test_the_seeded_app_set_comes_from_the_image_not_the_command_line(tmp_path, monkeypatch):
    """For a seeded create the `--apps` entries are OVERRIDES, not the bench app set: `apps_list`
    is rebuilt from the baked apps.txt and the overrides are grafted on top."""
    harness = _Harness(_config(tmp_path, apps_from="ghcr.io/fm/seed:v1"), tmp_path)
    _fake_image_transport(monkeypatch, apps="frappe\nhrms\n")
    harness.bench.app_manager.graft_apps.side_effect = lambda overrides, **kw: harness.events.append(
        f"graft_apps({[app.name for app in overrides]},stash={kw['stash']},use_run={kw['use_run']})"
    )

    harness.reraising_orchestrator(real=("_phase2_seed_from_image",)).create_bench()

    assert [app.name for app in harness.config.apps_list] == ["frappe", "hrms"]
    assert harness.events.only("graft_apps") == ["graft_apps(['erpnext'],stash=False,use_run=True)"]


def test_a_seeded_create_without_overrides_does_not_graft(tmp_path, monkeypatch):
    harness = _Harness(_config(tmp_path, apps_from="ghcr.io/fm/seed:v1"), tmp_path)
    harness.config.apps_list = []
    _fake_image_transport(monkeypatch)

    harness.reraising_orchestrator(real=("_phase2_seed_from_image",)).create_bench()

    assert harness.bench.app_manager.graft_apps.called is False


def test_a_requested_python_version_reinstalls_every_app_into_the_recreated_venv(tmp_path, monkeypatch):
    """`--python` with `--from-image` swaps the seeded toolchain, and every app -- baked plus
    overrides -- is reinstalled into it without re-cloning."""
    harness = _Harness(_config(tmp_path, apps_from="ghcr.io/fm/seed:v1"), tmp_path)
    _fake_image_transport(monkeypatch)
    harness.config.python_version = "3.11"
    harness.bench.app_manager.setup_python_and_node_environments.return_value = True
    harness.bench.app_manager.install_apps.side_effect = lambda **kw: harness.events.append(
        f"install_apps(skip_clone={kw['skip_clone']},use_run={kw['use_run']})"
    )

    harness.reraising_orchestrator(real=("_phase2_seed_from_image",)).create_bench()

    assert harness.bench.app_manager.setup_python_and_node_environments.call_args.kwargs == {
        "use_run": True,
        "recreate_python_env": True,
    }
    assert harness.events.only("install_apps") == ["install_apps(skip_clone=True,use_run=True)"]
    # `recreate_venv` only stashed the seeded image's own venv as `env.bak` to survive a
    # failed reinstall -- once apps are proven in the new one, the stash must be dropped.
    harness.bench.app_manager.commit_venv_backup.assert_called_once_with(use_run=True)


def test_a_venv_that_already_satisfies_the_request_is_left_alone(tmp_path, monkeypatch):
    """The setup helper no-ops when the image's venv already matches, and then there is nothing to
    reinstall."""
    harness = _Harness(_config(tmp_path, apps_from="ghcr.io/fm/seed:v1"), tmp_path)
    _fake_image_transport(monkeypatch)
    harness.config.node_version = "20"
    harness.bench.app_manager.setup_python_and_node_environments.return_value = False

    harness.reraising_orchestrator(real=("_phase2_seed_from_image",)).create_bench()

    assert harness.bench.app_manager.install_apps.called is False


def test_without_a_version_request_the_seeded_toolchain_is_never_touched(tmp_path, monkeypatch):
    harness = _Harness(_config(tmp_path, apps_from="ghcr.io/fm/seed:v1"), tmp_path)
    _fake_image_transport(monkeypatch)

    harness.reraising_orchestrator(real=("_phase2_seed_from_image",)).create_bench()

    assert harness.bench.app_manager.setup_python_and_node_environments.called is False


# --------------------------------------------------------------------------- phase 5 and phase 6


def test_phase_five_verifies_the_bench_after_saving_its_config(tmp_path):
    """The migration stamp and the config write come first; the liveness check is the last thing
    phase 5 does, and it raises rather than warns."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.is_bench_created.return_value = False
    orchestrator = harness.orchestrator(real=("_phase5_finalize",))

    orchestrator.create_bench()

    # Two `save_bench_config` calls now happen: the B24 early record before `new-site` (phase 4,
    # mocked here) and phase 5's own schema-stamp save, which is the one this test defends the
    # ordering of against `sync_workers_compose`.
    saves = [i for i, event in enumerate(harness.events) if event.startswith("save_bench_config")]
    assert len(saves) == 2
    assert harness.events.at("sync_workers_compose(start=True)") < saves[-1]
    assert harness.events.has("phase6_install_apps") is False
    orchestrator._handle_creation_failure.assert_called_once()
    assert "inactive or unresponsive" in str(orchestrator._handle_creation_failure.call_args[0][0])


def test_phase_five_stamps_the_current_fm_version_as_the_schema_state(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase5_finalize",)).create_bench()

    state = harness.config.schema_state
    assert state is not None
    assert state.version
    assert state.last_migration_date


def test_a_bench_only_create_is_stamped_and_saved_by_phase_five(tmp_path):
    """Bench-only runs phase 5 for real now, so the migration stamp and the config save are its
    job -- not a second copy inside a bench-only-only helper that could drift from it."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase5_finalize",)).create_bench(bench_only=True)

    assert harness.config.schema_state is not None
    harness.events.before("sync_workers_compose", "save_bench_config(migrate=None)")


def test_phase_five_preserves_a_stray_key_inside_schema_state_across_the_stamp(tmp_path):
    """SchemaState is extra="allow": a stray key already retained inside a loaded, legacy
    [migration_state] table must survive the version stamp this phase writes on every create,
    not just a `fm migrate` run (see bench_migration_state.py's set_bench_migration_version for
    the identical shape). A fresh SchemaState(version=..., last_migration_date=...)
    built without the stray kwarg would silently delete it from disk via
    toml_document.apply's prune. Real disk round trip: save_bench_config is rewired to the
    real export_to_toml/import_from_toml cycle so a prune would show up here too."""
    path = tmp_path / "bench_config.toml"
    toml = "\n".join(_TOP_LEVEL) + _APPS_TABLE + _SITES_TABLE
    toml += (
        '\n[migration_state]\nmigrated_to = "0.1.0"\n'
        'last_migration_date = "2020-01-01T00:00:00"\npinned_by_ops = "do-not-touch"\n'
    )
    tmp_path.mkdir(parents=True, exist_ok=True)
    path.write_text(toml)
    config = BenchConfig.import_from_toml(path)
    assert config.schema_state.model_extra == {"pinned_by_ops": "do-not-touch"}

    harness = _Harness(config, tmp_path)
    harness.bench.save_bench_config.side_effect = lambda *_a, **_k: config.export_to_toml(path)
    orchestrator = harness.orchestrator(real=("_phase5_finalize",))

    orchestrator._phase5_finalize(bench_only=True)

    reloaded = BenchConfig.import_from_toml(path)
    assert reloaded.schema_state.model_extra == {"pinned_by_ops": "do-not-touch"}
    # The stamp itself still does its real job: values actually change on every finalize.
    assert reloaded.schema_state.version != "0.1.0"
    assert reloaded.schema_state.last_migration_date != "2020-01-01T00:00:00"


def test_phase_six_installs_the_apps_and_never_runs_a_migrate(tmp_path):
    """Redundant on a fresh site: `install-app` already applies every patch, fixture and
    after_install hook for the app it just installed, so create no longer replays them through
    `bench migrate` (see `_phase6_install_apps`'s docstring)."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.reraising_orchestrator(real=("_phase6_install_apps",)).create_bench()

    assert harness.events.only("install_apps_to_site", "container_run") == ["install_apps_to_site"]
    assert harness.bench.app_manager._container_run.called is False


def test_a_failed_app_install_reports_guidance_offers_removal_and_fails(tmp_path):
    """The bench itself is configured and running; only the site-level installs failed. That still
    reports the reason as guidance and offers the teardown, but it no longer exits 0: a bench whose
    apps never installed is not the bench that was asked for."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.app_manager.install_apps_to_site.side_effect = RuntimeError("dependency conflict")
    orchestrator = harness.orchestrator(real=("_phase6_install_apps",))

    with pytest.raises(BenchException):
        orchestrator.create_bench()

    warned = " ".join(str(call) for call in harness.output.warning.call_args_list)
    assert "App Installation Failed" in warned
    assert "dependency conflict" in warned
    assert harness.events.only("remove_bench") == ["remove_bench"]
    orchestrator._handle_creation_failure.assert_not_called()


# --------------------------------------------------------------------------- failure handling


def test_a_creation_failure_offers_to_drop_the_schema_before_removing_the_bench(tmp_path):
    """`remove_bench` takes the compose file and the container with it, and the drop runs through
    the container, so the offer comes first."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))
    orchestrator._provisioned = harness.config.get_database_config(SITE)
    harness.output.prompt_ask.return_value = "no"

    with pytest.raises(RuntimeError, match="phase 5 died"):
        _fail(orchestrator, "phase 5 died")

    assert harness.output.prompt_ask.called is True
    assert harness.events.only("remove_bench") == ["remove_bench"]
    left = " ".join(str(call) for call in harness.output.effect.call_args_list)
    assert f"Left schema {SCHEMA}" in left


def test_declining_the_drop_is_the_default_answer(tmp_path):
    """Declining leaves the schema in place so the create can simply be re-run, and it is both the
    default and the non-interactive answer."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    orchestrator = harness.orchestrator()
    orchestrator._provisioned = harness.config.get_database_config(SITE)

    orchestrator._offer_to_drop_provisioned_schema()

    kwargs = harness.output.prompt_ask.call_args.kwargs
    assert kwargs["default"] == "no"
    assert kwargs["choices"] == ["yes", "no"]
    assert harness.bench.site_manager._container_exec_argv.called is False


def test_accepting_the_drop_hands_the_admin_password_over_on_stdin(tmp_path):
    """fm authors no SQL: the drop goes through Frappe's own `DbManager`, and the password travels
    on stdin rather than a flag, a file or a process listing."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    orchestrator = harness.orchestrator()
    orchestrator._provisioned = harness.config.get_database_config(SITE)
    harness.output.prompt_ask.return_value = "yes"

    orchestrator._offer_to_drop_provisioned_schema()

    call = harness.bench.site_manager._container_exec_argv.call_args
    argv = call[0][0]
    assert argv[1] == "-c"
    assert f'manager.drop_database("{SCHEMA}")' in argv[2]
    assert 'manager.delete_user("app_svc", "%")' in argv[2]
    assert ADMIN_PASSWORD not in argv[2]
    assert call.kwargs["stdin_data"] == f"{ADMIN_PASSWORD}\n"
    assert call.kwargs["workdir"] == CONTAINER_SITES_DIR


def test_a_failed_drop_says_the_schema_is_still_there(tmp_path):
    """fm will not hold the admin credentials on any later run, so this one is the operator's to
    clean up by hand."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    harness.bench.site_manager._container_exec_argv.side_effect = RuntimeError("no container")
    orchestrator = harness.orchestrator()
    orchestrator._provisioned = harness.config.get_database_config(SITE)
    harness.output.prompt_ask.return_value = "yes"

    orchestrator._offer_to_drop_provisioned_schema()

    assert "It is still" in str(harness.output.display_error.call_args_list)


def test_the_drop_is_offered_once_per_run(tmp_path):
    """Whatever else fails on the way out, the operator is asked exactly once."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    orchestrator = harness.orchestrator()
    orchestrator._provisioned = harness.config.get_database_config(SITE)

    orchestrator._offer_to_drop_provisioned_schema()
    orchestrator._offer_to_drop_provisioned_schema()

    assert harness.output.prompt_ask.call_count == 1


def test_nothing_provisioned_means_nothing_offered(tmp_path):
    """A create that failed before provisioning, or one that adopted an existing schema, has
    nothing fm may drop."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    orchestrator = harness.orchestrator()

    orchestrator._offer_to_drop_provisioned_schema()

    assert harness.output.prompt_ask.called is False


def test_without_the_admin_credentials_in_memory_no_drop_is_offered(tmp_path):
    """A drop needs the credentials this run was given; without them there is nothing to ask."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    orchestrator = harness.orchestrator()
    orchestrator._provisioned = harness.config.get_database_config(SITE)

    orchestrator._offer_to_drop_provisioned_schema()

    assert harness.output.prompt_ask.called is False


def test_a_bench_that_never_made_it_to_disk_still_fails_the_create(tmp_path):
    """`bench.exists` gates the CLEANUP -- there is nothing to remove -- but not the FAILURE.
    "Nothing to clean up" is not "nothing went wrong": a create that dies before `mkdir()` ever
    ran (the only phase-1 statement that runs before the directory exists) must still raise, or
    a script reading `$?` sees 0 for a bench that was never built."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.exists = False
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))

    with pytest.raises(RuntimeError, match="phase 1 died"):
        _fail(orchestrator, "phase 1 died")

    assert harness.events.has("remove_bench") is False
    assert "phase 1 died" not in str(harness.output.display_error.call_args_list)


def test_the_exception_text_itself_is_never_printed_by_this_method(tmp_path):
    """`cli_entrypoint` (main.py) is the one place a command's fatal error is printed now that
    every exit here raises instead of swallowing it; printing it here too showed the operator
    the same text twice. The log-path guidance survives because it is create-specific advice,
    not a restatement of the exception."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))
    harness.output.is_interactive.return_value = True

    with pytest.raises(RuntimeError, match="a distinctive phase five failure"):
        _fail(orchestrator, "a distinctive phase five failure")

    displayed = str(harness.output.display_error.call_args_list)
    assert "a distinctive phase five failure" not in displayed
    assert "Please check the logs" in displayed


def test_a_kept_bench_is_described_after_a_failure(tmp_path):
    """Declining removal must still fail the create -- see
    `test_an_interactive_failure_still_offers_to_remove_the_bench` for the accepting half."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.remove_status = False
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))

    with pytest.raises(RuntimeError, match="phase 5 died"):
        _fail(orchestrator, "phase 5 died")

    harness.events.before("remove_bench", "info")


def test_a_non_interactive_failure_leaves_the_bench_with_a_message_instead_of_crashing(tmp_path):
    """`remove_bench`'s own confirmation (`_confirm_removal`) sets `required_flag`, which
    `prompt_ask` checks ahead of any default, so it raises `NonInteractiveError` here whenever
    there is no TTY, no matter what default the confirmation itself carries. That used to
    propagate straight out of failure handling itself: an uncontrolled crash from deep inside
    `remove_bench`, with the half-created
    bench left on disk and nothing said about it anywhere. Declining is now the deliberate
    non-interactive answer, same as `_offer_to_drop_provisioned_schema` above it, but the bench
    being kept must be announced -- silence is the orphan this method exists to prevent. It still
    re-raises the ORIGINAL exception afterwards (see the next test): a message on its own does
    not fail the command, and a script or CI job reads the exit code, not this warning.
    """
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))
    harness.output.is_interactive.return_value = False

    with pytest.raises(RuntimeError, match="phase 5 died"):
        _fail(orchestrator, "phase 5 died")

    assert harness.events.has("remove_bench") is False
    warned = " ".join(str(call) for call in harness.output.warning.call_args_list)
    assert "Non-interactive" in warned
    assert str(harness.bench.path) in warned
    assert f"fmx delete {SITE} --yes" in warned
    assert "phase 5 died" not in str(harness.output.display_error.call_args_list)


def test_a_non_interactive_failed_create_does_not_report_success(tmp_path):
    """Pin the actual regression a live run caught: printing the warning above is not enough on
    its own. Before this, `_handle_creation_failure` returning normally let `_run_creation`'s
    `except` swallow the failure, `create_bench` return as if nothing had happened, and `fm
    create` exit 0 for a bench it never finished building. Assert on what carries the failure
    outward -- the exception `create_bench` itself now raises -- not on any printed text.
    """
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))
    harness.output.is_interactive.return_value = False
    orchestrator._phase5_finalize = MagicMock(side_effect=RuntimeError("phase 5 died"))

    with pytest.raises(RuntimeError, match="phase 5 died"):
        orchestrator.create_bench()

    assert harness.events.has("remove_bench") is False


def test_an_interactive_failure_still_offers_to_remove_the_bench(tmp_path):
    """The non-interactive branch must not swallow the ordinary, TTY-backed path above it, and an
    interactive failure must fail the command exactly like the non-interactive one does: the
    operator watching this run already saw the prompt and the error, but `$?` is read by whatever
    invoked `fm create`, not by the person at the terminal."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))
    harness.output.is_interactive.return_value = True

    with pytest.raises(RuntimeError, match="phase 5 died"):
        _fail(orchestrator, "phase 5 died")

    assert harness.events.only("remove_bench") == ["remove_bench"]
    assert harness.output.warning.called is False
    assert "phase 5 died" not in str(harness.output.display_error.call_args_list)


def test_an_interactive_failure_the_operator_accepting_removal_still_fails_and_bench_is_gone(tmp_path):
    """End to end through `create_bench`, not the `_fail` shortcut: an interactive create whose
    operator accepts the removal offer must still exit non-zero. `remove_status = True` is what
    `bench.remove_bench` returns when the operator accepted; the bench is gone and `bench.info()`
    (which describes what was LEFT behind) has nothing to describe, so it is not called."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))
    harness.output.is_interactive.return_value = True
    orchestrator._phase5_finalize = MagicMock(side_effect=RuntimeError("phase 5 died"))

    with pytest.raises(RuntimeError, match="phase 5 died"):
        orchestrator.create_bench()

    assert harness.events.only("remove_bench") == ["remove_bench"]
    assert harness.events.has("info") is False


def test_an_interactive_failure_the_operator_declines_removal_still_fails_and_bench_stays(tmp_path):
    """The declining half of the test above: the bench stays on disk (`remove_bench` returns
    False), `bench.info()` describes what was left, and the create still exits non-zero -- the
    exact contract the non-interactive branch already has, now shared by the interactive one."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.remove_status = False
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))
    harness.output.is_interactive.return_value = True
    orchestrator._phase5_finalize = MagicMock(side_effect=RuntimeError("phase 5 died"))

    with pytest.raises(RuntimeError, match="phase 5 died"):
        orchestrator.create_bench()

    harness.events.before("remove_bench", "info")


# --------------------------------------------------------------------------- --remove-on-failure
#
# The flag only changes the two `remove_on_failure=True` cells below; the two `remove_on_failure=
# False` (default) cells are already pinned above by
# `test_an_interactive_failure_still_offers_to_remove_the_bench` (interactive: prompts) and
# `test_a_non_interactive_failure_leaves_the_bench_with_a_message_instead_of_crashing`
# (non-interactive: declines and reports). The exit code stays non-zero in every one of the four
# cells: cleaning up on request is not the same as recovering.


def test_remove_on_failure_skips_the_interactive_prompt_and_removes(tmp_path):
    """Interactive, flag present: removed without asking, and the command still fails."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))
    harness.output.is_interactive.return_value = True

    with pytest.raises(RuntimeError, match="phase 5 died"):
        _fail(orchestrator, "phase 5 died", remove_on_failure=True)

    assert harness.bench.remove_bench.call_args.kwargs == {"prompt": False, "delete_fm_managed_db": True}
    assert harness.output.prompt_ask.called is False
    assert "phase 5 died" not in str(harness.output.display_error.call_args_list)




def test_remove_on_failure_removes_non_interactively_and_reports(tmp_path):
    """Non-interactive, flag present: removed, what was removed is reported, and the command
    still fails -- the opposite of the no-flag decline just above, which leaves the bench and
    only reports where it is."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))
    harness.output.is_interactive.return_value = False

    with pytest.raises(RuntimeError, match="phase 5 died"):
        _fail(orchestrator, "phase 5 died", remove_on_failure=True)

    assert harness.bench.remove_bench.call_args.kwargs == {"prompt": False, "delete_fm_managed_db": True}
    warned = " ".join(str(call) for call in harness.output.warning.call_args_list)
    assert "removed" in warned
    assert str(harness.bench.path) in warned
    assert "Non-interactive: leaving" not in warned


def test_remove_on_failure_never_reaches_a_kept_bench(tmp_path):
    """`bench.exists` still gates the CLEANUP exactly like the two branches it short-circuits: a
    create that never wrote a directory has nothing for the flag to remove either -- but the
    create still fails, flag or no flag, exactly like the no-flag case above."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.exists = False
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))

    with pytest.raises(RuntimeError, match="phase 1 died"):
        _fail(orchestrator, "phase 1 died", remove_on_failure=True)

    assert harness.events.has("remove_bench") is False


def test_remove_on_failure_still_leaves_an_external_schema_declined(tmp_path):
    """The judgement call: `--remove-on-failure` covers only the bench directory and its
    containers. A schema on a server fm does not own is a second, more dangerous prompt
    (`_offer_to_drop_provisioned_schema`), and it stays on its own non-interactive default --
    declined -- whether this flag is passed or not."""
    harness = _Harness(_config(tmp_path, external=True), tmp_path)
    harness.config.db_admin_user = ADMIN_USER
    harness.config.db_admin_password = ADMIN_PASSWORD
    orchestrator = harness.orchestrator(real=("_handle_creation_failure",))
    orchestrator._provisioned = harness.config.get_database_config(SITE)
    harness.output.is_interactive.return_value = False

    with pytest.raises(RuntimeError, match="phase 5 died"):
        _fail(orchestrator, "phase 5 died", remove_on_failure=True)

    left = " ".join(str(call) for call in harness.output.effect.call_args_list)
    assert f"Left schema {SCHEMA}" in left
    assert harness.bench.site_manager._container_exec_argv.called is False


# --------------------------------------------------------------------------- start_bench
#
# The other ordered workflow in this module. Same contract shape: which optional step runs under
# which flag, and in what order relative to the containers coming up.


def test_starting_a_bench_checks_its_images_then_starts_then_waits_then_saves(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator().start_bench()

    assert list(harness.events) == [
        "check_images",
        "docker_ops_start(services=[],force_recreate=False)",
        "wait_for_services",
        "save_bench_config(migrate=None)",
    ]


def test_admin_tools_are_left_alone_when_they_are_already_running(tmp_path):
    """A running admin-tools stack is not recreated."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.admin_tools.compose_file_manager.compose_path.exists.return_value = True

    harness.orchestrator().start_bench()

    assert harness.events.has("admin_tools_enable") is False


def test_admin_tools_that_are_down_get_enabled(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.admin_tools.compose_file_manager.compose_path.exists.return_value = True
    harness.bench.admin_tools.is_running.return_value = False

    harness.orchestrator().start_bench()

    assert harness.events.has("admin_tools_enable(force_recreate_container=False)") is True


def test_an_nginx_that_the_admin_tools_took_down_is_brought_back(tmp_path):
    """Enabling admin tools rewrites the shared compose and can leave nginx stopped, so it is
    started again -- only nginx, and only when it is actually down."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.admin_tools.compose_file_manager.compose_path.exists.return_value = True
    harness.bench._is_service_running.return_value = False

    harness.orchestrator().start_bench()

    assert harness.events.only("docker_ops_start") == [
        "docker_ops_start(services=[],force_recreate=False)",
        "docker_ops_start(services=['nginx'],force_recreate=False)",
    ]
    harness.events.before("docker_ops_start(services=['nginx']", "wait_for_services")


def test_a_running_nginx_is_not_restarted(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.admin_tools.compose_file_manager.compose_path.exists.return_value = True

    harness.orchestrator().start_bench()

    assert harness.events.only("docker_ops_start") == ["docker_ops_start(services=[],force_recreate=False)"]


def test_no_admin_tools_compose_means_no_nginx_heal_at_all(tmp_path):
    """The heal lives inside the admin-tools branch: a bench without them never checks nginx."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench._is_service_running.return_value = False

    harness.orchestrator().start_bench()

    assert harness.bench._is_service_running.called is False


def test_start_never_reconfigures_supervisor_or_the_workers_compose(tmp_path):
    """Those are `fmx update`'s job now; `start` only starts what is stopped."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator().start_bench()

    assert harness.bench.supervisor.setup_supervisor.called is False
    assert harness.bench.sync_workers_compose.called is False


def test_workers_are_only_started_when_their_compose_exists(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator().start_bench()

    assert harness.bench.workers.docker_client.compose.up.called is False


def test_an_already_running_bench_is_reported_as_state_not_action(tmp_path):
    """`fmx start` on a running bench must say so, not claim to have started anything."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.running = True

    harness.orchestrator().start_bench()

    harness.output.effect.assert_called_once_with(
        f"{SITE} is already running: 0 container(s) up", emoji_code=":white_check_mark:"
    )
    harness.output.print.assert_not_called()


def test_a_stopped_bench_reports_what_came_up(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.bench.running = False

    harness.orchestrator().start_bench()

    harness.output.effect.assert_not_called()
    harness.output.print.assert_called_once_with("0 container(s) up: ")


def test_a_main_compose_matching_the_record_is_left_alone(tmp_path):
    """B7: a main compose pinned to a different image than the deploy record must be re-rendered
    from the record before start brings anything up (same rule as workers' own re-pin) -- here
    it already matches, so nothing happens."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {"frappe": {"image": IMAGE_TAG}}

    harness.orchestrator().start_bench()

    harness.bench.docker_ops.render_image_compose.assert_not_called()


def test_a_main_compose_pinned_to_a_different_image_is_rerendered_from_the_record_before_start(tmp_path):
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {"frappe": {"image": "ghcr.io/fm/app:stale"}}

    harness.orchestrator().start_bench()

    harness.bench.docker_ops.render_image_compose.assert_called_once_with(IMAGE_TAG, IMAGE_NGINX_TAG)
    harness.events.before("render_image_compose", "docker_ops_start")


def test_a_mismatched_main_compose_is_left_alone_while_parked(tmp_path):
    """A mid-switch bench is the operator's to resolve (fmx switch --previous / dismiss) -- a
    plain start must not re-pin the compose out from under them."""
    config = _config(tmp_path, runtime="image")
    config.deployments.in_progress = InProgressDeploy(app_image=IMAGE_TAG, started_at="t0", phase="swap")
    harness = _Harness(config, tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {"frappe": {"image": "ghcr.io/fm/app:stale"}}

    harness.orchestrator().start_bench()

    harness.bench.docker_ops.render_image_compose.assert_not_called()


def test_a_rolling_render_stuck_on_the_unchanged_image_is_restored_before_start(tmp_path):
    """`fmx restart --rolling` killed mid-swap leaves frappe/nginx scaled with no
    `container_name` and the SAME image already in the compose -- the record comparison above
    never fires (nothing about the image changed), so this is the other half of B7's guard:
    restore the canonical shape on whatever image the file already has."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {
        "frappe": {"image": IMAGE_TAG},
        "nginx": {"image": IMAGE_NGINX_TAG},
    }
    harness.bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx", "socketio"]
    harness.bench.compose_file_manager.yml = {
        "services": {"frappe": {}, "nginx": {}, "socketio": {"container_name": "fm__app__socketio"}}
    }

    harness.orchestrator().start_bench()

    harness.bench.docker_ops.render_image_compose.assert_called_once_with(IMAGE_TAG, IMAGE_NGINX_TAG)
    harness.events.before("render_image_compose", "docker_ops_start")


def test_a_healed_rolling_render_force_recreates_the_scaled_web_services(tmp_path):
    """A killed `--rolling` leaves TWO live containers per scaled service; a plain `compose up`
    reconciles scale 2 -> 1 by keeping the PRE-SWAP container and discarding the one the swap had
    just brought up (confirmed against real `docker compose`) -- but that discarded replica was
    the last writer of frappe's shared `/fm-sockets/frappe.sock` control socket and of nginx's
    host-bound `/var/run/nginx.pid`, so the survivor is left pointing at dead state
    (`supervisorctl` hangs, `nginx -s reload` signals a pid that no longer exists). Only a
    force-recreate of the two scaled services, re-running their own entrypoints, reclaims both."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {
        "frappe": {"image": IMAGE_TAG},
        "nginx": {"image": IMAGE_NGINX_TAG},
    }
    harness.bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx", "socketio"]
    harness.bench.compose_file_manager.yml = {
        "services": {"frappe": {}, "nginx": {}, "socketio": {"container_name": "fm__app__socketio"}}
    }

    harness.orchestrator().start_bench()

    assert harness.events.only("docker_ops_start") == [
        "docker_ops_start(services=['frappe', 'nginx'],force_recreate=True)",
        "docker_ops_start(services=[],force_recreate=False)",
    ]
    harness.events.before("render_image_compose", "docker_ops_start(services=['frappe', 'nginx']")


def test_a_healed_rolling_render_removes_the_stale_pre_swap_replica_first(tmp_path):
    """Force-recreating both scaled services (above) still raced the pre-swap replica's own
    removal against the survivor's claim on its canonical name, confirmed against real `docker
    compose`: "Error when allocating new name: Conflict ... already in use", then "Error while
    Stopping" on the pre-swap one, both left behind, `fmx start` exit 1. The pre-swap replica --
    the one still holding the canonical `container_name` -- is removed directly first, before
    the force-recreate runs, so there is nothing left for it to race."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {
        "frappe": {"image": IMAGE_TAG},
        "nginx": {"image": IMAGE_NGINX_TAG},
    }
    harness.bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx", "socketio"]
    harness.bench.compose_file_manager.yml = {
        "services": {"frappe": {}, "nginx": {}, "socketio": {"container_name": "fm__app__socketio"}}
    }
    harness.bench.compose_file_manager.get_container_names.return_value = {
        "frappe": "fm__app__frappe",
        "nginx": "fm__app__nginx",
        "socketio": "fm__app__socketio",
    }
    harness.bench.docker_ops.docker_client.compose.get_all_services_status.return_value = [
        {"Service": "frappe", "Name": "fm__app__frappe", "State": "running"},
        {"Service": "frappe", "Name": "app-frappe-2", "State": "running"},
        {"Service": "nginx", "Name": "fm__app__nginx", "State": "running"},
        {"Service": "nginx", "Name": "app-nginx-2", "State": "running"},
        {"Service": "socketio", "Name": "fm__app__socketio", "State": "running"},
    ]
    harness.bench.docker_ops.docker_client.rm.side_effect = harness.events.hook(
        "docker_rm", formatter=lambda name, **kw: f"docker_rm({name},force={kw.get('force')})"
    )

    harness.orchestrator().start_bench()

    assert harness.events.only("docker_rm") == [
        "docker_rm(fm__app__frappe,force=True)",
        "docker_rm(fm__app__nginx,force=True)",
    ]
    harness.events.before("docker_rm(fm__app__frappe", "docker_ops_start(services=['frappe', 'nginx']")
    harness.events.before("docker_rm(fm__app__nginx", "docker_ops_start(services=['frappe', 'nginx']")


def test_a_healed_rolling_render_removes_nothing_when_only_one_replica_survives(tmp_path):
    """A stuck rolling-render shape on the compose FILE does not by itself mean two containers
    are actually live -- only the scale-down race needs the removal; a single survivor per
    service must be left alone."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {
        "frappe": {"image": IMAGE_TAG},
        "nginx": {"image": IMAGE_NGINX_TAG},
    }
    harness.bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx", "socketio"]
    harness.bench.compose_file_manager.yml = {
        "services": {"frappe": {}, "nginx": {}, "socketio": {"container_name": "fm__app__socketio"}}
    }
    harness.bench.compose_file_manager.get_container_names.return_value = {
        "frappe": "fm__app__frappe",
        "nginx": "fm__app__nginx",
        "socketio": "fm__app__socketio",
    }
    harness.bench.docker_ops.docker_client.compose.get_all_services_status.return_value = [
        {"Service": "frappe", "Name": "app-frappe-2", "State": "running"},
        {"Service": "nginx", "Name": "app-nginx-2", "State": "running"},
        {"Service": "socketio", "Name": "fm__app__socketio", "State": "running"},
    ]
    harness.bench.docker_ops.docker_client.rm.side_effect = harness.events.hook("docker_rm")

    harness.orchestrator().start_bench()

    assert harness.events.only("docker_rm") == []


def test_a_failed_stale_replica_removal_warns_but_still_force_recreates(tmp_path):
    """Removing the stale pre-swap replica is best effort: this only ever runs on an already
    broken shape, so a failure here must not abort the start, just leave the force-recreate
    below to hit the same conflict it would have hit without this -- not a new failure mode."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {
        "frappe": {"image": IMAGE_TAG},
        "nginx": {"image": IMAGE_NGINX_TAG},
    }
    harness.bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx", "socketio"]
    harness.bench.compose_file_manager.yml = {
        "services": {"frappe": {}, "nginx": {}, "socketio": {"container_name": "fm__app__socketio"}}
    }
    harness.bench.compose_file_manager.get_container_names.return_value = {
        "frappe": "fm__app__frappe",
        "nginx": "fm__app__nginx",
        "socketio": "fm__app__socketio",
    }
    harness.bench.docker_ops.docker_client.compose.get_all_services_status.return_value = [
        {"Service": "frappe", "Name": "fm__app__frappe", "State": "running"},
        {"Service": "frappe", "Name": "app-frappe-2", "State": "running"},
        {"Service": "nginx", "Name": "fm__app__nginx", "State": "running"},
        {"Service": "nginx", "Name": "app-nginx-2", "State": "running"},
    ]
    harness.bench.docker_ops.docker_client.rm.side_effect = DockerException(
        ["docker", "rm", "-f", "fm__app__frappe"], SubprocessOutput([], [], [], 1)
    )

    harness.orchestrator().start_bench()

    assert harness.output.warning.call_args_list, "a failed removal must be surfaced, not swallowed"
    assert harness.events.only("docker_ops_start") == [
        "docker_ops_start(services=['frappe', 'nginx'],force_recreate=True)",
        "docker_ops_start(services=[],force_recreate=False)",
    ]


def test_a_canonical_main_compose_is_never_re_rendered_just_because_it_is_checked(tmp_path):
    """Guard against the stuck-render check itself causing a spurious heal: every service
    already carries its `container_name`, so nothing is stuck and the render must not fire."""
    harness = _Harness(_config(tmp_path, runtime="image"), tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {
        "frappe": {"image": IMAGE_TAG},
        "nginx": {"image": IMAGE_NGINX_TAG},
    }
    harness.bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx", "socketio"]
    harness.bench.compose_file_manager.yml = {
        "services": {
            "frappe": {"container_name": "fm__app__frappe"},
            "nginx": {"container_name": "fm__app__nginx"},
            "socketio": {"container_name": "fm__app__socketio"},
        }
    }

    harness.orchestrator().start_bench()

    harness.bench.docker_ops.render_image_compose.assert_not_called()


def test_a_stuck_rolling_render_is_healed_even_while_parked(tmp_path):
    """A rolling `fmx switch` killed mid-swap leaves the SAME stripped shape behind a now-PARKED
    bench. Unlike an image mismatch (the operator's to resolve via `fmx switch`), the shape heal
    decides nothing about which image wins -- it re-renders on whatever image the file already
    has -- so it must still run here: it is what makes `_frappe_running` see the bench as up
    again, which `fmx switch --dismiss`/finish need to proceed past their own "is stopped" guard."""
    config = _config(tmp_path, runtime="image")
    config.deployments.in_progress = InProgressDeploy(app_image=IMAGE_TAG, started_at="t0", phase="swap")
    harness = _Harness(config, tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {
        "frappe": {"image": IMAGE_TAG},
        "nginx": {"image": IMAGE_NGINX_TAG},
    }
    harness.bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx"]
    harness.bench.compose_file_manager.yml = {"services": {"frappe": {}, "nginx": {}}}

    harness.orchestrator().start_bench()

    harness.bench.docker_ops.render_image_compose.assert_called_once_with(IMAGE_TAG, IMAGE_NGINX_TAG)


def test_a_mismatched_image_with_no_stuck_shape_still_stays_untouched_while_parked(tmp_path):
    """The image-mismatch re-pin is a different decision (which image the record says the bench
    should run) and stays the operator's to resolve via `fmx switch` -- confirmed against the
    SAME compose a stuck-shape heal would otherwise touch, so this is not passing by accident."""
    config = _config(tmp_path, runtime="image")
    config.deployments.in_progress = InProgressDeploy(app_image=IMAGE_TAG, started_at="t0", phase="swap")
    harness = _Harness(config, tmp_path)
    harness.bench.compose_file_manager.get_all_images.return_value = {
        "frappe": {"image": "ghcr.io/fm/app:stale"},
        "nginx": {"image": "ghcr.io/fm/app-nginx:stale"},
    }
    harness.bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx"]
    harness.bench.compose_file_manager.yml = {
        "services": {
            "frappe": {"container_name": "fm__app__frappe"},
            "nginx": {"container_name": "fm__app__nginx"},
        }
    }

    harness.orchestrator().start_bench()

    harness.bench.docker_ops.render_image_compose.assert_not_called()


def test_a_mount_bench_never_reads_or_re_renders_the_compose_from_a_record(tmp_path):
    """The record comparison is image-mode only: a mount bench has no `deployments.current` to
    compare against, and `render_image_compose` itself refuses a non-image bench."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator().start_bench()

    harness.bench.compose_file_manager.get_all_images.assert_not_called()
    harness.bench.docker_ops.render_image_compose.assert_not_called()


def _web_bench(*, up: tuple[str, ...] = ("frappe", "nginx", "socketio")) -> MagicMock:
    bench = MagicMock()
    names = {"frappe": "fm-x-frappe", "nginx": "fm-x-nginx", "socketio": "fm-x-socketio"}
    bench.compose_file_manager.get_container_names.return_value = names
    bench.docker_ops.docker_client.compose.get_all_services_status.return_value = [
        {"Service": service, "Name": name, "State": "running" if service in up else "exited"}
        for service, name in names.items()
    ]
    return bench


def test_missing_web_containers_is_empty_when_all_three_are_up():
    assert missing_web_containers(_web_bench()) == []


def test_missing_web_containers_names_a_service_whose_canonical_container_is_not_running():
    assert missing_web_containers(_web_bench(up=("nginx", "socketio"))) == ["frappe"]


def test_missing_web_containers_catches_a_container_running_under_the_wrong_name():
    """A rolling swap interrupted mid-scale can leave a replica up under docker compose's own
    auto-generated name instead of the canonical one -- matched by NAME, not service state."""
    bench = _web_bench()
    bench.docker_ops.docker_client.compose.get_all_services_status.return_value = [
        {"Service": "frappe", "Name": "x_frappe_1", "State": "running"},
        {"Service": "nginx", "Name": "fm-x-nginx", "State": "running"},
        {"Service": "socketio", "Name": "fm-x-socketio", "State": "running"},
    ]
    assert missing_web_containers(bench) == ["frappe"]


def test_missing_web_containers_reports_nothing_when_the_probe_has_no_information():
    """Empty is "no information", not "everything is missing" -- an uninitialised bench or a
    probe failure must not be reported as every web container being down."""
    bench = MagicMock()
    bench.compose_file_manager.get_container_names.return_value = {}
    assert missing_web_containers(bench) == []


# --------------------------------------------------------------------------- alias domains
#
# An alias is an alternate hostname FOR ONE SITE, so it is recorded under `[sites."<site>"]` and
# not on the bench: a bench-level list could not say which of a bench's sites a hostname reached.
# Every assertion here therefore reads the alias list off the site entry it belongs to.

SIBLING = "shop.example.com"


def _aliases(harness: _Harness, site: str = SITE) -> list[str]:
    """The alternate hostnames recorded for `site`; the bench's own site unless asked otherwise."""
    return harness.config.sites[site].alias_domains


def _add_sibling_site(harness: _Harness, *aliases: str) -> None:
    """A second site in the same bench. Its name and these aliases belong to IT, which is the
    whole point of the ownership guard below."""
    harness.config.sites[SIBLING] = SiteConfig(alias_domains=list(aliases))


def test_a_sites_own_domain_cannot_be_added_as_its_own_alias(tmp_path):
    """Dropped, not refused: the rest of the request still applies."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator().update_alias_domains(add_domains=[SITE, "extra.example.com"])

    assert _aliases(harness) == ["extra.example.com"]
    assert f"Dropped '{SITE}'" in str(harness.output.info.call_args_list)


def test_a_sites_own_domain_cannot_be_removed_at_all(tmp_path):
    """Refused, because there is no sane thing to do with the request: a site's name IS its
    canonical domain, so it is not an alias anyone can take away."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator()

    with pytest.raises(ValueError) as exception:
        orchestrator.update_alias_domains(remove_domains=[SITE])

    assert str(exception.value) == f"Cannot remove '{SITE}': it is the site's own domain, not an alias."
    assert harness.events.has("save_bench_config") is False


@pytest.mark.parametrize(
    "domain",
    [
        pytest.param(SIBLING, id="the-siblings-own-name"),
        pytest.param("cart.example.com", id="an-alias-of-the-sibling"),
    ],
)
def test_a_domain_a_sibling_site_already_serves_is_refused(tmp_path, domain):
    """`get_site_mappings` is keyed by domain, so a hostname recorded under two sites of the same
    bench would resolve to whichever entry was written last. The request is refused instead of
    quietly taking the domain off the site that owns it."""
    harness = _Harness(_config(tmp_path), tmp_path)
    _add_sibling_site(harness, "cart.example.com")
    orchestrator = harness.orchestrator()

    with pytest.raises(ValueError) as exception:
        orchestrator.update_alias_domains(add_domains=[domain])

    assert str(exception.value) == (
        f"Cannot add '{domain}' to '{SITE}': it already belongs to site '{SIBLING}' in this bench."
    )
    # Refused before anything was recorded or rendered: neither site moved.
    assert _aliases(harness) == []
    assert _aliases(harness, SIBLING) == ["cart.example.com"]
    assert harness.bench.generate_compose.called is False
    assert harness.events.has("save_bench_config") is False


def test_a_no_op_request_saves_nothing_and_touches_no_container(tmp_path):
    """Adding an alias that is already there and removing one that is not: nothing changed, so
    nothing is written and nginx is not recreated."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.config.sites[SITE].alias_domains = ["www.example.com"]

    harness.orchestrator().update_alias_domains(add_domains=["www.example.com"], remove_domains=["gone.example.com"])

    assert harness.events.has("save_bench_config") is False
    assert harness.bench.generate_compose.called is False
    assert "No changes to apply" in str(harness.output.print.call_args_list)
    infoed = str(harness.output.info.call_args_list)
    assert f"already an alias of '{SITE}'" in infoed
    assert f"not an alias of '{SITE}'" in infoed


def test_an_applied_change_regenerates_the_compose_before_saving_the_config(tmp_path):
    """Order reversed deliberately. `generate_compose` is handed `export_to_compose_inputs()` from
    the in-memory config and never reads the file back, so writing bench_config.toml LAST means a
    render failure leaves nothing on disk to roll back. The alias list is still stored sorted."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.config.sites[SITE].alias_domains = ["b.example.com"]

    harness.orchestrator().update_alias_domains(add_domains=["a.example.com"])

    assert _aliases(harness) == ["a.example.com", "b.example.com"]
    assert f"Added aliases to '{SITE}': a.example.com" in str(harness.output.effect.call_args_list)
    harness.events.before("generate_compose", "save_bench_config")
    assert harness.bench.docker_client.compose.up.call_args.kwargs == {
        "services": ["nginx"],
        "detach": True,
        "pull": "never",
        "force_recreate": True,
    }


def test_the_stale_nginx_vhost_is_deleted_so_it_gets_rebuilt(tmp_path):
    """`default.conf` is generated on container start; leaving the old one would serve the old
    domain list."""
    harness = _Harness(_config(tmp_path), tmp_path)
    conf = harness.root / "configs" / "nginx" / "conf" / "conf.d" / "default.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("server { server_name old; }")

    harness.orchestrator().update_alias_domains(add_domains=["a.example.com"])

    assert conf.exists() is False


def test_a_render_failure_never_leaves_the_new_alias_on_disk(tmp_path):
    """The previous shape saved bench_config.toml FIRST, so a compose failure left the new alias on
    disk while the `except` arm restored the old list in memory only and threw it away with the
    process. The next fm run then read an alias that compose and nginx did not have.

    Two things now prevent that: the render happens before the explicit save, and the restore is
    persisted, because `ensure_fm_nginx_confs` (reached through `generate_compose`) can write the
    file on its own when it mints an auth password. So whatever is on disk afterwards is the OLD
    list, never the requested one."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.config.sites[SITE].alias_domains = ["a.example.com"]
    saved: list[list[str]] = []
    harness.bench.save_bench_config.side_effect = lambda *_a, **_k: saved.append(list(_aliases(harness)))
    harness.bench.generate_compose.side_effect = RuntimeError("template blew up")
    orchestrator = harness.orchestrator()

    with pytest.raises(Exception, match="Failed to update alias domains: template blew up"):
        orchestrator.update_alias_domains(add_domains=["b.example.com"])

    assert all("b.example.com" not in written for written in saved), saved
    assert _aliases(harness) == ["a.example.com"]


def test_a_render_failure_restores_the_alias_list_of_the_site_it_addressed(tmp_path):
    """The rollback is per SITE, which is the thing a bench-level list could not do: the update
    addressed the sibling, so the sibling's old list is what comes back -- in memory and in the
    persisted restore -- and the bench's own site, which was never part of the request, is left
    exactly as it was."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.config.sites[SITE].alias_domains = ["a.example.com"]  # alternates for SITE
    _add_sibling_site(harness, "cart.example.com")  # ...and for SIBLING
    saved: list[list[str]] = []
    harness.bench.save_bench_config.side_effect = lambda *_a, **_k: saved.append(list(_aliases(harness, SIBLING)))
    harness.bench.generate_compose.side_effect = RuntimeError("template blew up")
    orchestrator = harness.orchestrator()

    with pytest.raises(Exception, match="Failed to update alias domains: template blew up"):
        orchestrator.update_alias_domains(add_domains=["b.example.com"], site=SIBLING)

    assert _aliases(harness, SIBLING) == ["cart.example.com"]
    assert _aliases(harness) == ["a.example.com"]
    assert saved == [["cart.example.com"]]


def test_a_wildcard_alias_is_flagged_as_needing_dns01(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator().update_alias_domains(add_domains=["*.example.com"])

    assert "requires DNS-01 challenge" in str(harness.output.warning.call_args_list)


def test_added_aliases_come_with_the_command_that_gets_them_a_certificate(tmp_path):
    """SSL is deliberately NOT automatic for aliases, so the operator is told how to ask."""
    harness = _Harness(_config(tmp_path), tmp_path)

    harness.orchestrator().update_alias_domains(add_domains=["a.example.com"])

    # BENCH/DOMAIN, not "BENCH DOMAIN": the two-argument form fm used to print is rejected by
    # click before fm sees it, so the advice could not be run as given.
    assert f"fmx ssl add {SITE}/a.example.com" in str(harness.output.print.call_args_list)


def test_removing_an_alias_needs_no_certificate_advice(tmp_path):
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.config.sites[SITE].alias_domains = ["a.example.com"]

    harness.orchestrator().update_alias_domains(remove_domains=["a.example.com"])

    assert _aliases(harness) == []
    assert f"Removed aliases from '{SITE}': a.example.com" in str(harness.output.effect.call_args_list)
    assert "fmx ssl add" not in str(harness.output.print.call_args_list)


def test_a_failure_puts_the_alias_list_back_the_way_it_was(tmp_path):
    """The in-memory config was already mutated before the write, so the rollback is what keeps a
    failed update from leaving the site claiming a domain the bench does not serve."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.config.sites[SITE].alias_domains = ["a.example.com"]
    harness.bench.save_bench_config.side_effect = RuntimeError("disk full")
    orchestrator = harness.orchestrator()

    with pytest.raises(Exception, match="Failed to update alias domains: disk full"):
        orchestrator.update_alias_domains(add_domains=["b.example.com"])

    assert _aliases(harness) == ["a.example.com"]


def test_update_alias_domains_confirms_the_proxy_for_the_added_domains(tmp_path):
    """A new alias never replaces the bench's own nginx container, so `confirm_proxy_serving`'s
    IP check would prove nothing -- this confirms the alias's own upstream marker instead."""
    harness = _Harness(_config(tmp_path), tmp_path)
    orchestrator = harness.orchestrator()

    orchestrator.update_alias_domains(add_domains=["a.example.com", "b.example.com"])

    orchestrator.confirm_proxy_serving_domains.assert_called_once_with(["a.example.com", "b.example.com"])


def test_update_alias_domains_skips_the_proxy_confirm_on_a_remove_only_call(tmp_path):
    """Nothing new was added, so there is nothing for the shared proxy to confirm."""
    harness = _Harness(_config(tmp_path), tmp_path)
    harness.config.sites[SITE].alias_domains = ["a.example.com"]
    orchestrator = harness.orchestrator()

    orchestrator.update_alias_domains(remove_domains=["a.example.com"])

    orchestrator.confirm_proxy_serving_domains.assert_not_called()
