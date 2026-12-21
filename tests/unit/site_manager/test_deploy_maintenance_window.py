"""`set_maintenance_mode`'s own window (B33): Frappe 16 defaults
`allow_reads_during_maintenance` to True and caches the merged config per web worker for 60s
(frappe/config.py site_cache), so the plain flag alone no longer makes the site 503 promptly.
These pin that turning maintenance ON also zeroes the companion key and reloads the right web
process for prod vs dev, that turning it OFF restores (never clobbers) whatever an operator had
there, touches nothing when this instance never turned it on, and that the before/after poll
aborts (ON) or only warns (OFF) depending on which side of the window failed to show up.

The reload itself has its own history (B33's alok E6 abort): the dev program lives inside a
supervisor `[group:...]`, so it needs `group:program`, while fmx strips every group when it writes
the prod configs, so prod needs the bare name. Both names are DERIVED from what actually reaches
the container -- the real `Docker/frappe/frappe-dev.conf`, and the files
`BenchSupervisor._write_split_configs` writes from a real render of `templates/supervisor.conf.tmpl`
-- not re-typed, so a rename or a change to the split fails this file instead of a release.
"""

import configparser
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from jinja2 import Template

from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.site_manager.bench_config import (
    BenchRuntime,
    FMBenchEnvType,
    InProgressDeploy,
    SwitchConfig,
    WorkersConfig,
)
from frappe_manager.site_manager.modules.deploy_orchestrator import (
    ALLOW_READS_DURING_MAINTENANCE_KEY,
    DEV_WEB_SUPERVISOR_PROGRAM,
    MAINTENANCE_PAGE_MARKER,
    PROD_WEB_SUPERVISOR_PROGRAM,
    DeployError,
    DeployOrchestrator,
)
from frappe_manager.utils.helpers import get_template_path

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _supervisor_group_for(conf_text: str, program: str) -> str:
    """The `[group:...]` section name that wraps `program` in a real supervisor conf. Raises if
    `program` is not inside any group -- i.e. would be addressable by its bare name, which would
    mean there is no bug left here to guard against."""
    config = configparser.ConfigParser(allow_no_value=True, strict=False, interpolation=None)
    config.read_string(conf_text)
    for section in config.sections():
        if not section.startswith("group:"):
            continue
        programs = [p.strip() for p in config[section].get("programs", "").split(",")]
        if program in programs:
            return section.split(":", 1)[1]
    raise AssertionError(f"{program} is not inside any [group:...] section")


def _dev_web_supervisor_group() -> str:
    """Off the real dev image's own conf file -- not a copy that could drift from it."""
    conf_path = _REPO_ROOT / "Docker" / "frappe" / "frappe-dev.conf"
    return _supervisor_group_for(conf_path.read_text(), DEV_WEB_SUPERVISOR_PROGRAM)


def _prod_supervisor_conf_as_written(tmp_path: Path) -> configparser.ConfigParser:
    """What a prod container's supervisord actually reads: the real template, rendered with the
    SAME context `BenchSupervisor.generate_supervisor_config` uses (`bench_name` is a literal
    there), then put through the real `_write_split_configs` and read back from disk."""
    from frappe_manager.site_manager.modules.bench_supervisor import BenchSupervisor

    context = {
        "bench_dir": "/workspace/frappe-bench",
        "sites_dir": "/workspace/frappe-bench/sites",
        "user": "frappe",
        "use_rq": True,
        "http_timeout": 120,
        "node": "/workspace/frappe-bench/.fnm/aliases/default/bin/node",
        "webserver_port": 80,
        "gunicorn_workers": 1,
        "gunicorn_max_requests": 1000,
        "gunicorn_max_requests_jitter": 100,
        "gunicorn_threads": 1,
        "bench_name": "frappe-bench",
        "background_workers": 1,
        "bench_cmd": "/opt/user/.bin/bench",
        "workers": {},
        "multi_queue_consumption": True,
        "supervisor_startretries": 10,
    }
    tmp_path.mkdir(parents=True, exist_ok=True)
    rendered = Template(get_template_path("supervisor.conf.tmpl").read_text()).render(**context)
    parsed = configparser.ConfigParser(allow_no_value=True, strict=False, interpolation=None)
    parsed.read_string(rendered)
    supervisor = BenchSupervisor.__new__(BenchSupervisor)
    supervisor.logger = MagicMock()
    supervisor.output = MagicMock()
    BenchSupervisor._write_split_configs(supervisor, parsed, tmp_path)
    written = configparser.ConfigParser(allow_no_value=True, strict=False, interpolation=None)
    written.read([str(p) for p in sorted(tmp_path.glob("*.fm.supervisor.conf"))])
    return written


SITE = "shop.localhost"
MAINTENANCE_BODY = f"<html>{MAINTENANCE_PAGE_MARKER}</html>"


def _probe_result(body: str, code: str) -> SubprocessOutput:
    lines = ([body] if body else []) + [f"FM_MAINTENANCE_CODE:{code}"]
    return SubprocessOutput(stdout=lines, stderr=[], combined=lines, exit_code=0)


class FakeExec:
    """`_exec_frappe` test double: curl probes answer from a queue (the last answer repeats,
    so a poll that outlasts the queue keeps getting a real answer instead of an IndexError);
    every other command (set-config, supervisorctl) is just recorded."""

    def __init__(self, probe_responses=()):
        self.probe_responses = list(probe_responses)
        self.calls: list[str] = []
        self._curl_count = 0

    def __call__(self, command, user="frappe", exec_timeout=None):
        self.calls.append(command)
        if command.startswith("curl"):
            if not self.probe_responses:
                return _probe_result("", "200")
            idx = min(self._curl_count, len(self.probe_responses) - 1)
            self._curl_count += 1
            return _probe_result(*self.probe_responses[idx])
        return SubprocessOutput(stdout=[], stderr=[], combined=[], exit_code=0)


class FailingReloadExec(FakeExec):
    """Same curl-probe behaviour as `FakeExec`, but the supervisorctl reload command itself
    raises -- proving `set_maintenance_mode` names a failed reload in its own error instead of
    reporting an identical-looking plain timeout when the page never appears either way."""

    def __call__(self, command, user="frappe", exec_timeout=None):
        if command.startswith("supervisorctl"):
            self.calls.append(command)
            raise RuntimeError("frappe-bench-frappe-dev: ERROR (no such process)")
        return super().__call__(command, user=user)


def make_orch(tmp_path, environment_type=FMBenchEnvType.prod, common_config=None):
    bench_path = tmp_path / "bench"
    sites_dir = bench_path / "workspace" / "frappe-bench" / "sites"
    sites_dir.mkdir(parents=True, exist_ok=True)
    common_path = sites_dir / "common_site_config.json"
    common_path.write_text(json.dumps(common_config or {}))

    def get_common():
        return json.loads(common_path.read_text())

    def set_common(data: dict):
        current = json.loads(common_path.read_text())
        current.update(data)
        common_path.write_text(json.dumps(current))

    config = SimpleNamespace(
        runtime=BenchRuntime.image,
        image="reg.example/shop:v2",
        name="mybench",
        switch=SwitchConfig(),
        workers=WorkersConfig(),
        root_path=str(tmp_path),
        deployments=None,
        apps_list=[],
        apps_from=None,
        redis=None,
        site_names=[SITE],
        environment_type=environment_type,
        export_to_toml=MagicMock(),
    )
    bench = SimpleNamespace(
        name="mybench",
        site_name=SITE,
        primary_domain=SITE,
        domains=[SITE],
        path=bench_path,
        bench_config=config,
        docker_client=MagicMock(),
        compose_file_manager=MagicMock(),
        docker_ops=MagicMock(),
        workers=MagicMock(),
        get_common_bench_config=MagicMock(side_effect=get_common),
        set_common_bench_config=MagicMock(side_effect=set_common),
        unmanaged_site_dirs=MagicMock(return_value=[]),
    )
    orch = DeployOrchestrator(bench, output_handler=MagicMock())
    return orch, common_path


@pytest.fixture(autouse=True)
def _no_real_sleep():
    """The poll's `time.sleep` would otherwise burn real wall-clock time (up to 30s per test)."""
    with patch("frappe_manager.site_manager.modules.deploy_orchestrator.time.sleep"):
        yield


class TestEnabling:
    def test_writes_maintenance_mode_and_zeroes_allow_reads(self, tmp_path):
        orch, common_path = make_orch(tmp_path)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)

        assert any(
            c.endswith(f"--site {SITE} set-config -g maintenance_mode 1") for c in orch._exec_frappe.calls
        )
        assert json.loads(common_path.read_text())[ALLOW_READS_DURING_MAINTENANCE_KEY] == 0

    def test_reloads_the_prod_web_process_with_a_graceful_hup(self, tmp_path):
        """The name must be one supervisord knows: the program exists, ungrouped, in the files fmx
        writes (a group-qualified name answered 'no such process' on a real prod bench)."""
        written = _prod_supervisor_conf_as_written(tmp_path / "conf")
        assert f"program:{PROD_WEB_SUPERVISOR_PROGRAM}" in written.sections()
        assert not any(s.startswith("group:") for s in written.sections())

        orch, _ = make_orch(tmp_path, environment_type=FMBenchEnvType.prod)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)

        assert any(c.endswith(f"signal HUP {PROD_WEB_SUPERVISOR_PROGRAM}") for c in orch._exec_frappe.calls)
        assert not any(DEV_WEB_SUPERVISOR_PROGRAM in c for c in orch._exec_frappe.calls)

    def test_reloads_the_dev_web_process_with_a_plain_restart(self, tmp_path):
        """werkzeug does not survive HUP and the dev program is autorestart=false, so dev gets a
        supervisor restart instead of a signal."""
        orch, _ = make_orch(tmp_path, environment_type=FMBenchEnvType.dev)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)

        # Same group-qualification requirement as prod, parsed off the real dev conf file.
        group = _dev_web_supervisor_group()
        assert any(f"restart {group}:{DEV_WEB_SUPERVISOR_PROGRAM}" in c for c in orch._exec_frappe.calls)
        assert not any("signal HUP" in c for c in orch._exec_frappe.calls)

    def test_aborts_before_migrate_when_the_page_never_appears(self, tmp_path):
        orch, _ = make_orch(tmp_path)
        # Every poll attempt sees a normal 200 -- the maintenance page never shows up.
        orch._exec_frappe = FakeExec([("", "200")])

        with pytest.raises(DeployError, match="never answered the maintenance page"):
            orch.set_maintenance_mode(1)

    def test_enable_confirm_required_false_warns_instead_of_aborting(self, tmp_path):
        """`_deploy_impl` passes this when resolving a park whose own earlier health gate already
        found THESE live containers unresponsive -- the confirm can never pass against a container
        already known dead, and the documented recovery (`fmx switch --previous --restore-db`)
        must proceed rather than abort on the same failure the park already recorded."""
        orch, _ = make_orch(tmp_path)
        orch._exec_frappe = FakeExec([("", "200")])

        orch.set_maintenance_mode(1, enable_confirm_required=False)

        assert any(
            "never answered the maintenance page" in str(c.args) and "proceeding anyway" in str(c.args)
            for c in orch.output.warning.call_args_list
        )

    def test_blames_a_failed_reload_in_its_own_abort_message(self, tmp_path):
        """A reload that itself failed (B33's alok E6 shape) must be named in the abort, not
        reported as an identical-looking plain timeout."""
        orch, _ = make_orch(tmp_path, environment_type=FMBenchEnvType.dev)
        orch._exec_frappe = FailingReloadExec([("", "200")])

        with pytest.raises(DeployError, match="reload itself failed"):
            orch.set_maintenance_mode(1)

        assert any(
            "Could not reload the web process" in str(c.args) for c in orch.output.warning.call_args_list
        )

    def test_probe_carries_the_site_host_header_in_prod(self, tmp_path):
        orch, _ = make_orch(tmp_path, environment_type=FMBenchEnvType.prod)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)

        curl_calls = [c for c in orch._exec_frappe.calls if c.startswith("curl")]
        assert curl_calls
        assert all(f"Host: {SITE}" in c for c in curl_calls)

    def test_dev_probe_carries_the_site_host_header_too(self, tmp_path):
        """A dev bench routes by `Host:` exactly like prod once it serves more than one site --
        it only looked optional on a single-site bench pinned to `default_site`."""
        orch, _ = make_orch(tmp_path, environment_type=FMBenchEnvType.dev)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)

        curl_calls = [c for c in orch._exec_frappe.calls if c.startswith("curl")]
        assert curl_calls
        assert all(f"Host: {SITE}" in c for c in curl_calls)


class TestDisabling:
    def test_restores_the_operators_own_prior_value(self, tmp_path):
        """An operator who already had `allow_reads_during_maintenance` set must get that exact
        value back, not fm's own 0 left behind."""
        orch, common_path = make_orch(tmp_path, common_config={ALLOW_READS_DURING_MAINTENANCE_KEY: True})
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(1)
        assert json.loads(common_path.read_text())[ALLOW_READS_DURING_MAINTENANCE_KEY] == 0

        orch._exec_frappe = FakeExec([("ok", "200")])
        orch.set_maintenance_mode(0)

        assert json.loads(common_path.read_text())[ALLOW_READS_DURING_MAINTENANCE_KEY] is True

    def test_removes_the_key_this_switch_added(self, tmp_path):
        orch, common_path = make_orch(tmp_path, common_config={})
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(1)
        assert ALLOW_READS_DURING_MAINTENANCE_KEY in json.loads(common_path.read_text())

        orch._exec_frappe = FakeExec([("ok", "200")])
        orch.set_maintenance_mode(0)

        assert ALLOW_READS_DURING_MAINTENANCE_KEY not in json.loads(common_path.read_text())

    def test_leaves_an_operators_pre_existing_maintenance_alone(self, tmp_path):
        """`set_maintenance_mode(0)` with no matching `(1)` in this instance's lifetime -- an
        operator's own maintenance_mode fm never turned on -- must not touch the companion key
        at all, in either direction."""
        orch, common_path = make_orch(tmp_path, common_config={ALLOW_READS_DURING_MAINTENANCE_KEY: False})
        orch._exec_frappe = FakeExec([("ok", "200")])

        orch.set_maintenance_mode(0)

        assert json.loads(common_path.read_text())[ALLOW_READS_DURING_MAINTENANCE_KEY] is False
        orch.bench.set_common_bench_config.assert_not_called()

    def test_warns_but_does_not_raise_when_the_site_never_recovers(self, tmp_path):
        orch, _ = make_orch(tmp_path)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(1)

        # Every poll attempt after clearing still sees the maintenance page.
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(0)  # must not raise

        assert any("did not answer 200/404" in str(c.args) for c in orch.output.warning.call_args_list)

    def test_warns_with_the_reload_blame_when_clearing_also_failed_to_reload(self, tmp_path):
        orch, _ = make_orch(tmp_path)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(1)

        # The clearing reload itself fails AND the page still looks like maintenance either way.
        orch._exec_frappe = FailingReloadExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(0)  # must not raise

        assert any(
            "did not answer 200/404" in str(c.args) and "reload itself failed" in str(c.args)
            for c in orch.output.warning.call_args_list
        )


def _park(app_image="new:v2") -> InProgressDeploy:
    return InProgressDeploy(app_image=app_image, started_at="2026-01-01T00:00:00+00:00", phase="prepare")


class TestParkRecordedRestore:
    """`[deployments.in_progress]` records what THIS park's own FIRST `set_maintenance_mode(1)`
    found, so a clear (dismiss/finish/go-back/rollback) restores exactly that even from a BRAND
    NEW orchestrator: a kill between the `(1)` and the matching `(0)` loses the first instance's
    own `_allow_reads_prior`/`_allow_reads_touched`, but not the persisted record.
    """

    def test_dismiss_in_a_fresh_orchestrator_restores_the_operators_prior_allow_reads(self, tmp_path):
        orch, common_path = make_orch(tmp_path, common_config={ALLOW_READS_DURING_MAINTENANCE_KEY: True})
        orch.config.deployments = SimpleNamespace(in_progress=_park())
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(1)  # the switch enabling maintenance -- "killed" right after

        # A brand new orchestrator: its OWN `_allow_reads_prior`/`_allow_reads_touched` are back at
        # their defaults, carrying forward only what the first call PERSISTED onto the park record.
        carried = InProgressDeploy(**orch._in_progress().model_dump())
        orch2, _ = make_orch(tmp_path, common_config=json.loads(common_path.read_text()))
        orch2.config.deployments = SimpleNamespace(in_progress=carried)
        orch2._exec_frappe = FakeExec([("ok", "200")])

        orch2.set_maintenance_mode(0)  # --dismiss, in the new process

        assert json.loads(common_path.read_text())[ALLOW_READS_DURING_MAINTENANCE_KEY] is True

    def test_dismiss_in_a_fresh_orchestrator_removes_allow_reads_when_it_was_absent(self, tmp_path):
        orch, common_path = make_orch(tmp_path, common_config={})
        orch.config.deployments = SimpleNamespace(in_progress=_park())
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(1)

        carried = InProgressDeploy(**orch._in_progress().model_dump())
        orch2, _ = make_orch(tmp_path, common_config=json.loads(common_path.read_text()))
        orch2.config.deployments = SimpleNamespace(in_progress=carried)
        orch2._exec_frappe = FakeExec([("ok", "200")])

        orch2.set_maintenance_mode(0)

        assert ALLOW_READS_DURING_MAINTENANCE_KEY not in json.loads(common_path.read_text())

    def test_a_finish_retry_does_not_mistake_its_own_earlier_writes_for_the_operators(self, tmp_path):
        """A finish/go-back retry on an already-parked switch calls `set_maintenance_mode(1)`
        again -- by then `maintenance_mode`/`pause_scheduler`/`allow_reads` are already fm's OWN
        writes from the first (killed) attempt. The retry must not re-read those as if they were
        the operator's, or finishing after it would leave fm's own values behind instead of the
        operator's."""
        orch, common_path = make_orch(tmp_path, common_config={ALLOW_READS_DURING_MAINTENANCE_KEY: True})
        orch.config.deployments = SimpleNamespace(in_progress=_park())
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(1)  # first attempt, "killed" right after

        # Retry: a fresh orchestrator carrying the recorded park forward, same as `_begin_in_progress`
        # does for a finish/go-back -- calls set_maintenance_mode(1) AGAIN.
        carried = InProgressDeploy(**orch._in_progress().model_dump())
        orch2, _ = make_orch(tmp_path, common_config=json.loads(common_path.read_text()))
        orch2.config.deployments = SimpleNamespace(in_progress=carried)
        orch2._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch2.set_maintenance_mode(1)  # the retry's OWN enable call

        assert orch2._in_progress().allow_reads_prior is True  # still the operator's, not fm's own 0

        orch2._exec_frappe = FakeExec([("ok", "200")])
        orch2.set_maintenance_mode(0)  # this retry succeeds and clears

        assert json.loads(common_path.read_text())[ALLOW_READS_DURING_MAINTENANCE_KEY] is True


class TestParkCouplesScheduler:
    """A switch's own park window now pauses `pause_scheduler` alongside `maintenance_mode`, the
    same belt `set_scheduler_paused` describes for `worker_drain.frappe_maintenance_mode` --
    and clears it on the same found/restore rule as `maintenance_mode` and `allow_reads`."""

    def test_the_switch_pauses_the_scheduler_too_and_clears_it_on_dismiss(self, tmp_path):
        orch, _ = make_orch(tmp_path)
        orch.config.deployments = SimpleNamespace(in_progress=_park())
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)
        assert any(c.endswith("set-config -g pause_scheduler 1") for c in orch._exec_frappe.calls)

        orch._exec_frappe = FakeExec([("ok", "200")])
        orch.set_maintenance_mode(0)
        assert any(c.endswith("set-config -g pause_scheduler 0") for c in orch._exec_frappe.calls)

    def test_no_park_means_no_scheduler_pause_from_set_maintenance_mode(self, tmp_path):
        """Non-switch callers (`fm update`'s redis-queue cutover) already get `pause_scheduler`
        from `worker_drain.frappe_maintenance_mode` itself; `set_maintenance_mode` pausing it too
        with no park open would double it."""
        orch, _ = make_orch(tmp_path)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)

        assert not any("pause_scheduler" in c for c in orch._exec_frappe.calls)

    def test_dismiss_leaves_pause_scheduler_on_when_the_operator_had_it_on(self, tmp_path):
        orch, _ = make_orch(tmp_path, common_config={"pause_scheduler": 1})
        orch.config.deployments = SimpleNamespace(in_progress=_park())
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(1)

        orch._exec_frappe = FakeExec([("ok", "200")])
        orch.set_maintenance_mode(0)

        assert not any(c.endswith("set-config -g pause_scheduler 0") for c in orch._exec_frappe.calls)

    def test_dismiss_leaves_maintenance_mode_on_when_the_operator_had_it_on(self, tmp_path):
        """Symmetric with `pause_scheduler`: an operator's own pre-existing `maintenance_mode` is
        not this switch's to clear either -- not just the allow-reads companion key."""
        orch, _ = make_orch(tmp_path, common_config={"maintenance_mode": 1})
        orch.config.deployments = SimpleNamespace(in_progress=_park())
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(1)

        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(0)

        assert not any(c.endswith("set-config -g maintenance_mode 0") for c in orch._exec_frappe.calls)
        # No clearing poll either: the page is SUPPOSED to stay up, so a 503 there is not a failure.
        assert not any(c.startswith("curl") for c in orch._exec_frappe.calls)

    def test_nothing_changes_when_the_operator_set_everything_themselves(self, tmp_path):
        """`maintenance_mode`, `pause_scheduler` and `allow_reads` all already set by the operator
        before the switch ever ran: the whole enable/dismiss cycle must leave all three exactly
        where they started."""
        common_config = {
            "maintenance_mode": 1,
            "pause_scheduler": 1,
            ALLOW_READS_DURING_MAINTENANCE_KEY: False,
        }
        orch, common_path = make_orch(tmp_path, common_config=dict(common_config))
        orch.config.deployments = SimpleNamespace(in_progress=_park())
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(1)

        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])
        orch.set_maintenance_mode(0)

        assert json.loads(common_path.read_text()) == common_config
