"""`set_maintenance_mode`'s own window (B33): Frappe 16 defaults
`allow_reads_during_maintenance` to True and caches the merged config per web worker for 60s
(frappe/config.py site_cache), so the plain flag alone no longer makes the site 503 promptly.
These pin that turning maintenance ON also zeroes the companion key and reloads the right web
process for prod vs dev, that turning it OFF restores (never clobbers) whatever an operator had
there, touches nothing when this instance never turned it on, and that the before/after poll
aborts (ON) or only warns (OFF) depending on which side of the window failed to show up.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.site_manager.bench_config import BenchRuntime, FMBenchEnvType, SwitchConfig, WorkersConfig
from frappe_manager.site_manager.modules.deploy_orchestrator import (
    ALLOW_READS_DURING_MAINTENANCE_KEY,
    DEV_WEB_SUPERVISOR_PROGRAM,
    MAINTENANCE_PAGE_MARKER,
    PROD_WEB_SUPERVISOR_PROGRAM,
    DeployError,
    DeployOrchestrator,
)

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

    def __call__(self, command, user="frappe"):
        self.calls.append(command)
        if command.startswith("curl"):
            if not self.probe_responses:
                return _probe_result("", "200")
            idx = min(self._curl_count, len(self.probe_responses) - 1)
            self._curl_count += 1
            return _probe_result(*self.probe_responses[idx])
        return SubprocessOutput(stdout=[], stderr=[], combined=[], exit_code=0)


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
        orch, _ = make_orch(tmp_path, environment_type=FMBenchEnvType.prod)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)

        assert any(
            f"signal HUP {PROD_WEB_SUPERVISOR_PROGRAM}" in c for c in orch._exec_frappe.calls
        )
        assert not any(DEV_WEB_SUPERVISOR_PROGRAM in c for c in orch._exec_frappe.calls)

    def test_reloads_the_dev_web_process_with_a_plain_restart(self, tmp_path):
        """werkzeug does not survive HUP and the dev program is autorestart=false, so dev gets a
        supervisor restart instead of a signal."""
        orch, _ = make_orch(tmp_path, environment_type=FMBenchEnvType.dev)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)

        assert any(f"restart {DEV_WEB_SUPERVISOR_PROGRAM}" in c for c in orch._exec_frappe.calls)
        assert not any("signal HUP" in c for c in orch._exec_frappe.calls)

    def test_aborts_before_migrate_when_the_page_never_appears(self, tmp_path):
        orch, _ = make_orch(tmp_path)
        # Every poll attempt sees a normal 200 -- the maintenance page never shows up.
        orch._exec_frappe = FakeExec([("", "200")])

        with pytest.raises(DeployError, match="never answered the maintenance page"):
            orch.set_maintenance_mode(1)

    def test_probe_carries_the_site_host_header_in_prod(self, tmp_path):
        orch, _ = make_orch(tmp_path, environment_type=FMBenchEnvType.prod)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)

        curl_calls = [c for c in orch._exec_frappe.calls if c.startswith("curl")]
        assert curl_calls
        assert all(f"Host: {SITE}" in c for c in curl_calls)

    def test_dev_probe_carries_no_host_header(self, tmp_path):
        orch, _ = make_orch(tmp_path, environment_type=FMBenchEnvType.dev)
        orch._exec_frappe = FakeExec([(MAINTENANCE_BODY, "503")])

        orch.set_maintenance_mode(1)

        curl_calls = [c for c in orch._exec_frappe.calls if c.startswith("curl")]
        assert curl_calls
        assert all("Host:" not in c for c in curl_calls)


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
