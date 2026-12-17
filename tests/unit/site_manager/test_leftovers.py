"""Leftover detection (jobs paused, Frappe maintenance_mode, drifted containers) run once by
every bench-mutating command's lock, and read again by `fm info`/`fm list`.
"""

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from frappe_manager.site_manager.modules.leftovers import (
    BenchLeftovers,
    _rolling_config_hash,
    check_and_warn,
    check_leftovers,
    clear_abandoned_maintenance_page,
    mismatch_label,
    mismatched_containers,
)
from frappe_manager.utils.process_lock import acquire, bench_lock_path
from tests.yaml_io import dump_yaml, load_yaml

BENCH = "mybench"


def _compose(*, exists=True, container_names=None, hashes=None, labels=None, yml=None, compose_path=None):
    cfm = MagicMock()
    cfm.exists.return_value = exists
    cfm.get_container_names.return_value = {} if container_names is None else container_names
    cfm.yml = {"services": {}} if yml is None else yml
    cfm.compose_path = compose_path if compose_path is not None else Path("/tmp/fmx-leftovers-test/docker-compose.yml")
    docker_client = MagicMock()
    docker_client.compose.config_hash.return_value = {} if hashes is None else hashes
    docker_client.compose.docker_compose_cmd = ["docker", "compose", "-f", cfm.compose_path.as_posix()]
    docker_client.container_labels.return_value = {} if labels is None else labels
    return cfm, docker_client


def _bench(tmp_path, *, deployments=None, compose=None, workers=None, admin_tools=None, docker_client=None):
    cfm, dc = compose or _compose()
    return SimpleNamespace(
        name=BENCH,
        path=tmp_path,
        bench_config=SimpleNamespace(deployments=deployments, site_names=[], sites=None, name=BENCH),
        compose_file_manager=cfm,
        docker_client=docker_client or dc,
        workers=workers,
        admin_tools=admin_tools,
    )


def _sites_dir(tmp_path):
    d = tmp_path / "workspace" / "frappe-bench" / "sites"
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- jobs paused


def test_jobs_suspended_true_when_the_exec_script_exits_zero(tmp_path):
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.return_value = None
    assert check_leftovers(bench, lock_held_by_caller=True).jobs_paused_untracked is True


def test_jobs_suspended_false_when_the_exec_script_exits_nonzero(tmp_path):
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.side_effect = RuntimeError("exit 1")
    assert check_leftovers(bench, lock_held_by_caller=True).jobs_paused_untracked is False


def test_jobs_suspended_false_with_no_docker_client(tmp_path):
    bench = _bench(tmp_path)
    bench.docker_client = None
    assert check_leftovers(bench, lock_held_by_caller=True).jobs_paused_untracked is False


def test_a_recorded_pause_is_not_reported_as_a_leftover(tmp_path):
    """`[jobs].paused_at` -- set by `fmx jobs pause` -- means a suspended queue is deliberate,
    not a kill -9's leftover, even though an un-asked probe would still say "suspended"."""
    bench = _bench(tmp_path)
    bench.bench_config.jobs = SimpleNamespace(paused_at="2026-12-01T10:00:00+00:00")
    bench.docker_client.compose.exec.return_value = None
    leftovers = check_leftovers(bench, lock_held_by_caller=True)
    assert leftovers.jobs_paused_untracked is False
    assert leftovers.any is False


# --------------------------------------------------------------------------- maintenance_mode


def test_maintenance_on_reads_the_frappe_flag_from_common_site_config(tmp_path):
    (_sites_dir(tmp_path) / "common_site_config.json").write_text(json.dumps({"maintenance_mode": 1}))
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.side_effect = RuntimeError("not suspended")
    assert check_leftovers(bench, lock_held_by_caller=True).maintenance_on is True


def test_maintenance_off_when_the_flag_is_zero_or_absent(tmp_path):
    (_sites_dir(tmp_path) / "common_site_config.json").write_text(json.dumps({"maintenance_mode": 0}))
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.side_effect = RuntimeError("not suspended")
    assert check_leftovers(bench, lock_held_by_caller=True).maintenance_on is False


def test_maintenance_off_when_the_file_is_missing(tmp_path):
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.side_effect = RuntimeError("not suspended")
    assert check_leftovers(bench, lock_held_by_caller=True).maintenance_on is False


# --------------------------------------------------------------------------- pause_scheduler


def test_scheduler_paused_reads_the_frappe_flag_from_common_site_config(tmp_path):
    (_sites_dir(tmp_path) / "common_site_config.json").write_text(json.dumps({"pause_scheduler": 1}))
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.side_effect = RuntimeError("not suspended")
    assert check_leftovers(bench, lock_held_by_caller=True).scheduler_paused is True


def test_scheduler_paused_off_when_the_flag_is_zero_or_absent(tmp_path):
    (_sites_dir(tmp_path) / "common_site_config.json").write_text(json.dumps({"pause_scheduler": 0}))
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.side_effect = RuntimeError("not suspended")
    assert check_leftovers(bench, lock_held_by_caller=True).scheduler_paused is False


def test_scheduler_paused_off_when_the_file_is_missing(tmp_path):
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.side_effect = RuntimeError("not suspended")
    assert check_leftovers(bench, lock_held_by_caller=True).scheduler_paused is False


def test_scheduler_paused_is_independent_of_maintenance_mode(tmp_path):
    """A stray `pause_scheduler=1` left by a killed restart/update/apps-add/stop must be reported
    even when `maintenance_mode` itself is off -- the two keys are set/cleared independently by
    `worker_drain.frappe_maintenance_mode` now, so a leftover check keyed off maintenance_mode
    alone would miss this."""
    (_sites_dir(tmp_path) / "common_site_config.json").write_text(
        json.dumps({"maintenance_mode": 0, "pause_scheduler": 1})
    )
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.side_effect = RuntimeError("not suspended")
    leftovers = check_leftovers(bench, lock_held_by_caller=True)
    assert leftovers.maintenance_on is False
    assert leftovers.scheduler_paused is True
    assert leftovers.any is True


# --------------------------------------------------------------------------- container drift


def test_mismatched_containers_reports_a_service_whose_hash_disagrees(tmp_path):
    compose = _compose(
        container_names={"frappe": "mybench-frappe"},
        hashes={"frappe": "hash-from-file"},
        labels={"mybench-frappe": {"com.docker.compose.config-hash": "hash-from-container"}},
    )
    bench = _bench(tmp_path, compose=compose)
    assert mismatched_containers(bench) == ["frappe"]


def test_mismatched_containers_empty_when_hashes_agree(tmp_path):
    compose = _compose(
        container_names={"frappe": "mybench-frappe"},
        hashes={"frappe": "same"},
        labels={"mybench-frappe": {"com.docker.compose.config-hash": "same"}},
    )
    bench = _bench(tmp_path, compose=compose)
    assert mismatched_containers(bench) == []


def test_mismatched_containers_empty_when_the_compose_file_does_not_exist(tmp_path):
    compose = _compose(exists=False)
    bench = _bench(tmp_path, compose=compose)
    assert mismatched_containers(bench) == []


def test_mismatched_containers_empty_when_the_container_was_never_created(tmp_path):
    """A service with no label entry (not yet created) has nothing to compare against -- not a
    drift, just absent."""
    compose = _compose(container_names={"frappe": "mybench-frappe"}, hashes={"frappe": "x"}, labels={})
    bench = _bench(tmp_path, compose=compose)
    assert mismatched_containers(bench) == []


def test_mismatched_containers_spans_workers_and_admin_tools_too(tmp_path):
    workers_compose, workers_dc = _compose(
        container_names={"long-worker": "mybench-long-worker"},
        hashes={"long-worker": "a"},
        labels={"mybench-long-worker": {"com.docker.compose.config-hash": "b"}},
    )
    bench = _bench(tmp_path, workers=SimpleNamespace(compose_file_manager=workers_compose, docker_client=workers_dc))
    assert mismatched_containers(bench) == ["long-worker"]


def test_mismatched_containers_ignores_a_rolling_swap_survivor(tmp_path):
    """A post-rolling-swap survivor was stamped with the ROLLING render's hash (no
    `container_name`); it must not drift-warn forever just because the canonical re-render that
    follows restores `container_name` and so hashes differently."""
    compose_path = tmp_path / "docker-compose.yml"
    compose = _compose(
        container_names={"frappe": "mybench-frappe"},
        hashes={"frappe": "canonical-hash"},
        labels={"mybench-frappe": {"com.docker.compose.config-hash": "rolling-hash"}},
        yml={"services": {"frappe": {"container_name": "mybench-frappe", "image": "x"}}},
        compose_path=compose_path,
    )
    bench = _bench(tmp_path, compose=compose)
    with patch(
        "frappe_manager.site_manager.modules.leftovers.run",
        return_value=SimpleNamespace(stdout=b"frappe rolling-hash\n", returncode=0),
    ):
        assert mismatched_containers(bench) == []


def _docker_compose_or_skip() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    if subprocess.run(["docker", "compose", "version"], capture_output=True, check=False).returncode != 0:  # noqa: S607
        pytest.skip("docker compose is not available")


def test_rolling_config_hash_resolves_a_relative_bind_against_the_real_compose_directory(tmp_path):
    """Image-runtime benches bind-mount relatively (`./workspace/frappe-bench/sites:...`), resolved
    by compose against the COMPOSE FILE'S directory. The scratch render used to land in a bare
    tempdir with no `--project-directory`, so that bind resolved under the tempdir instead of the
    bench directory and the hash came out different from the real, in-place render forever --
    this is the actual mechanism behind the false "do not match their compose file" warning on
    every image-runtime rolling swap. Runs real `docker compose`, not a mock, because the bug is
    in what directory compose resolves paths against, not in anything `_rolling_config_hash`
    decides on its own."""
    _docker_compose_or_skip()
    bench_dir = tmp_path / "mybench"
    (bench_dir / "workspace" / "frappe-bench" / "sites").mkdir(parents=True)
    compose_path = bench_dir / "docker-compose.yml"
    yml = {
        "services": {
            "frappe": {
                "image": "busybox:fmx-rolling-hash-test",
                "container_name": "mybench-frappe",
                "volumes": ["./workspace/frappe-bench/sites:/workspace/frappe-bench/sites"],
            }
        }
    }
    compose_path.write_text(dump_yaml(yml))
    cfm = MagicMock()
    cfm.compose_path = compose_path
    cfm.yml = load_yaml(compose_path.read_text())
    docker_client = MagicMock()
    docker_client.docker_compose_cmd = ["docker", "compose", "-f", compose_path.as_posix()]

    rolling = _rolling_config_hash(cfm, docker_client)

    # Ground truth: the real post-swap survivor is stamped by compose rendering this SAME
    # stripped shape IN PLACE, beside the real file -- not in a tempdir.
    stripped = load_yaml(compose_path.read_text())
    del stripped["services"]["frappe"]["container_name"]
    compose_path.write_text(dump_yaml(stripped))
    real = subprocess.run(  # noqa: S603
        ["docker", "compose", "-f", compose_path.as_posix(), "config", "--hash", "*"],  # noqa: S607
        capture_output=True,
        check=False,
    )
    assert real.returncode == 0
    real_hash = dict(line.split(" ", 1) for line in real.stdout.decode().splitlines())

    assert rolling == real_hash


def test_mismatched_containers_still_reports_a_real_image_change_despite_the_rolling_fallback(tmp_path):
    """The rolling-render fallback only forgives the `container_name` difference -- a label that
    matches NEITHER the canonical nor the rolling hash (a real image/env change) still drifts."""
    compose_path = tmp_path / "docker-compose.yml"
    compose = _compose(
        container_names={"frappe": "mybench-frappe"},
        hashes={"frappe": "canonical-hash"},
        labels={"mybench-frappe": {"com.docker.compose.config-hash": "stale-hash"}},
        yml={"services": {"frappe": {"container_name": "mybench-frappe", "image": "x"}}},
        compose_path=compose_path,
    )
    bench = _bench(tmp_path, compose=compose)
    with patch(
        "frappe_manager.site_manager.modules.leftovers.run",
        return_value=SimpleNamespace(stdout=b"frappe rolling-hash\n", returncode=0),
    ):
        assert mismatched_containers(bench) == ["frappe"]


def test_mismatch_label_names_workers_only_when_only_workers_drifted():
    assert mismatch_label({"workers": ["long-worker"]}) == " (worker image)"
    assert mismatch_label({"bench": ["nginx"]}) == " (image)"
    assert mismatch_label({"workers": ["w"], "bench": ["nginx"]}) == ""


# --------------------------------------------------------------------------- parked exception


def test_parked_bench_skips_jobs_maintenance_and_scheduler_checks_but_not_containers(tmp_path):
    (_sites_dir(tmp_path) / "common_site_config.json").write_text(
        json.dumps({"maintenance_mode": 1, "pause_scheduler": 1})
    )
    compose = _compose(
        container_names={"frappe": "mybench-frappe"},
        hashes={"frappe": "a"},
        labels={"mybench-frappe": {"com.docker.compose.config-hash": "b"}},
    )
    bench = _bench(tmp_path, deployments=SimpleNamespace(in_progress=object()), compose=compose)
    bench.docker_client.compose.exec.return_value = None

    leftovers = check_leftovers(bench, lock_held_by_caller=True)

    assert leftovers.parked is True
    assert leftovers.jobs_paused_untracked is False
    assert leftovers.maintenance_on is False
    assert leftovers.scheduler_paused is False
    assert leftovers.mismatched_services == ["frappe"]


# --------------------------------------------------------------------------- "this command holds the lock"


def test_lock_held_by_caller_skips_the_probe_even_while_another_handle_is_open(tmp_path):
    """The bug this guards: a naive probe would re-flock the SAME bench this command already
    holds exclusively and read that as "someone else is running", silently suppressing the
    jobs/maintenance checks on every single invocation."""
    path = bench_lock_path(BENCH)
    handle = acquire(path, exclusive=True, holder="restart")
    try:
        bench = _bench(tmp_path)
        bench.docker_client.compose.exec.return_value = None
        assert check_leftovers(bench, lock_held_by_caller=True).jobs_paused_untracked is True
    finally:
        handle.close()


def test_a_quick_reader_sees_jobs_paused_when_the_lock_is_free(tmp_path):
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.return_value = None
    assert check_leftovers(bench, lock_held_by_caller=False).jobs_paused_untracked is True


def test_a_quick_reader_is_suppressed_while_another_command_holds_the_lock(tmp_path):
    path = bench_lock_path(BENCH)
    handle = acquire(path, exclusive=True, holder="restart")
    try:
        bench = _bench(tmp_path)
        bench.docker_client.compose.exec.return_value = None
        leftovers = check_leftovers(bench, lock_held_by_caller=False)
        assert leftovers.jobs_paused_untracked is False
        assert leftovers.maintenance_on is False
    finally:
        handle.close()


# --------------------------------------------------------------------------- never fails a command


def test_a_detection_error_never_raises_out_of_check_leftovers(tmp_path):
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.side_effect = Exception("boom")
    bench.compose_file_manager.exists.side_effect = Exception("boom")
    leftovers = check_leftovers(bench, lock_held_by_caller=True)
    assert leftovers == BenchLeftovers(
        parked=False, jobs_paused_untracked=False, maintenance_on=False, scheduler_paused=False, mismatched={}
    )


def test_a_malformed_bench_config_degrades_to_not_parked_rather_than_raising(tmp_path):
    class _ExplodingConfig:
        @property
        def deployments(self):
            raise RuntimeError("boom")

    bench = _bench(tmp_path)
    bench.bench_config = _ExplodingConfig()
    leftovers = check_leftovers(bench, lock_held_by_caller=True)
    assert leftovers.parked is False


def test_mismatched_containers_never_raises_when_a_project_probe_breaks(tmp_path):
    cfm = MagicMock()
    cfm.exists.side_effect = Exception("boom")
    bench = _bench(tmp_path, compose=(cfm, MagicMock()))
    assert mismatched_containers(bench) == []


def test_check_and_warn_computes_then_prints_in_one_call(tmp_path):
    """The hook `process_lock._check_bench_leftovers` calls: one call must both compute and
    report, so a mutating command never does the computation itself."""
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.return_value = None
    output = MagicMock()

    leftovers = check_and_warn(bench, output, lock_held_by_caller=True)

    assert leftovers.jobs_paused_untracked is True
    output.warning.assert_called_once()


# --------------------------------------------------------------------------- warn() text


def test_warn_names_the_resume_command_for_paused_jobs(tmp_path):
    output = MagicMock()
    warn_leftovers = BenchLeftovers(jobs_paused_untracked=True)
    from frappe_manager.site_manager.modules.leftovers import warn

    warn(_bench(tmp_path), output, warn_leftovers)
    message = output.warning.call_args.args[0]
    assert f"fmx jobs resume {BENCH}" in message
    assert "paused" in message


def test_warn_names_the_recreate_command_for_mismatched_containers(tmp_path):
    output = MagicMock()
    warn_leftovers = BenchLeftovers(mismatched={"workers": ["long-worker"]})
    from frappe_manager.site_manager.modules.leftovers import warn

    warn(_bench(tmp_path), output, warn_leftovers)
    message = output.warning.call_args.args[0]
    assert f"fmx restart {BENCH} --recreate" in message
    assert "(worker image)" in message


def test_warn_maintenance_fix_reloads_prod_web_via_signal_hup(tmp_path):
    """The config write alone leaves Frappe's 60s per-worker cache serving the OLD value
    (measured 58-59s) -- the fix line must also reload the web process, built from the SAME
    constants `deploy_orchestrator._reload_frappe_web` uses so the two cannot drift."""
    from frappe_manager.site_manager.bench_config import FMBenchEnvType
    from frappe_manager.site_manager.modules.leftovers import warn

    output = MagicMock()
    bench = _bench(tmp_path)
    bench.bench_config.environment_type = FMBenchEnvType.prod

    warn(bench, output, BenchLeftovers(maintenance_on=True))

    message = output.warning.call_args.args[0]
    assert (
        f"fmx shell {BENCH} -c 'bench --site {BENCH} set-config -g maintenance_mode 0 "
        "&& supervisorctl -c /opt/user/supervisord.conf signal HUP frappe-bench-frappe-web'"
    ) in message


def test_warn_maintenance_fix_reloads_dev_web_via_restart(tmp_path):
    """Dev's werkzeug server does not survive a HUP, so it gets a plain supervisor restart of
    its group:program instead of prod's signal."""
    from frappe_manager.site_manager.bench_config import FMBenchEnvType
    from frappe_manager.site_manager.modules.leftovers import warn

    output = MagicMock()
    bench = _bench(tmp_path)
    bench.bench_config.environment_type = FMBenchEnvType.dev

    warn(bench, output, BenchLeftovers(maintenance_on=True))

    message = output.warning.call_args.args[0]
    assert (
        f"fmx shell {BENCH} -c 'bench --site {BENCH} set-config -g maintenance_mode 0 "
        "&& supervisorctl -c /opt/user/supervisord.conf restart frappe-bench-dev:frappe-bench-frappe-dev'"
    ) in message


def test_warn_names_the_fix_for_a_stray_pause_scheduler(tmp_path):
    output = MagicMock()
    warn_leftovers = BenchLeftovers(scheduler_paused=True)
    from frappe_manager.site_manager.modules.leftovers import warn

    warn(_bench(tmp_path), output, warn_leftovers)
    message = output.warning.call_args.args[0]
    assert "set-config -g pause_scheduler 0" in message
    assert "paused" in message


def test_warn_prints_nothing_when_nothing_was_found(tmp_path):
    output = MagicMock()
    from frappe_manager.site_manager.modules.leftovers import warn

    warn(_bench(tmp_path), output, BenchLeftovers())
    output.warning.assert_not_called()


# --------------------------------------------------------------------------- python runtime split


def _python_exec(versions: dict) -> MagicMock:
    """A ``compose.exec`` stand-in keyed by ``service=`` -- ``frappe`` and ``schedule`` share
    ONE docker client (``schedule`` lives in the bench's own compose project, not the separate
    ``workers`` one), so a single ``.return_value`` cannot tell them apart."""

    def _exec(*, service, **kwargs):
        if service not in versions:
            raise RuntimeError(f"no stub for service {service!r}")
        return SimpleNamespace(exit_code=0, combined=[f"Python {versions[service]}"])

    return MagicMock(side_effect=_exec)


def test_python_split_is_none_when_nothing_is_pinned(tmp_path):
    """No ``python_version`` configured means there is nothing to diverge FROM."""
    compose = _compose(container_names={"frappe": "fm__mybench__frappe", "schedule": "fm__mybench__schedule"})
    bench = _bench(tmp_path, compose=compose)
    bench.docker_client.compose.exec = _python_exec({"frappe": "3.14.2", "schedule": "3.14.2"})
    assert check_leftovers(bench, lock_held_by_caller=True).python_split is None


def test_python_split_is_none_when_web_and_workers_agree(tmp_path):
    compose = _compose(container_names={"frappe": "fm__mybench__frappe", "schedule": "fm__mybench__schedule"})
    bench = _bench(tmp_path, compose=compose)
    bench.bench_config.python_version = "3.14"
    bench.docker_client.compose.exec = _python_exec({"frappe": "3.14.2", "schedule": "3.14.5"})

    assert check_leftovers(bench, lock_held_by_caller=True).python_split is None


def test_python_split_is_reported_when_web_and_workers_disagree(tmp_path):
    """The measured bug: killed between the web restart and the worker restart, some workers
    keep the old interpreter while the rest run the new one."""
    compose = _compose(container_names={"frappe": "fm__mybench__frappe", "schedule": "fm__mybench__schedule"})
    bench = _bench(tmp_path, compose=compose)
    bench.bench_config.python_version = "3.14"
    bench.docker_client.compose.exec = _python_exec({"frappe": "3.14.2", "schedule": "3.12.14"})

    leftovers = check_leftovers(bench, lock_held_by_caller=True)

    assert leftovers.python_split == ("3.14.2", "3.12.14")
    assert leftovers.any is True


def test_the_python_check_can_be_skipped_so_list_pays_no_container_execs_for_it(tmp_path):
    """`fmx list` runs this once per bench; the two execs the split check costs are skipped there."""
    compose = _compose(container_names={"frappe": "fm__mybench__frappe", "schedule": "fm__mybench__schedule"})
    bench = _bench(tmp_path, compose=compose)
    bench.bench_config.python_version = "3.14"
    bench.docker_client.compose.exec = _python_exec({"frappe": "3.14.2", "schedule": "3.12.14"})

    leftovers = check_leftovers(bench, lock_held_by_caller=True, check_python=False)

    assert leftovers.python_split is None
    assert not any(c.kwargs.get("service") == "schedule" for c in bench.docker_client.compose.exec.call_args_list)


def test_python_split_is_skipped_when_the_probe_errors(tmp_path):
    compose = _compose(container_names={"frappe": "fm__mybench__frappe", "schedule": "fm__mybench__schedule"})
    bench = _bench(tmp_path, compose=compose)
    bench.bench_config.python_version = "3.14"
    bench.docker_client.compose.exec.side_effect = Exception("boom")

    assert check_leftovers(bench, lock_held_by_caller=True).python_split is None


def test_python_split_is_skipped_when_there_is_no_worker_tier(tmp_path):
    bench = _bench(tmp_path)
    bench.bench_config.python_version = "3.14"
    bench.docker_client.compose.exec.return_value = SimpleNamespace(exit_code=0, combined=["Python 3.14.2"])

    assert check_leftovers(bench, lock_held_by_caller=True).python_split is None


def test_python_split_is_skipped_on_a_parked_bench(tmp_path):
    compose = _compose(container_names={"frappe": "fm__mybench__frappe", "schedule": "fm__mybench__schedule"})
    bench = _bench(tmp_path, deployments=SimpleNamespace(in_progress=object()), compose=compose)
    bench.bench_config.python_version = "3.14"
    bench.docker_client.compose.exec = _python_exec({"frappe": "3.14.2", "schedule": "3.12.14"})

    assert check_leftovers(bench, lock_held_by_caller=True).python_split is None


def test_python_split_falls_back_to_the_separate_workers_project_when_theres_no_schedule(tmp_path):
    """A bench whose own compose project has no ``schedule`` (none configured) still has its
    separate ``workers`` project checked."""
    workers_cfm = MagicMock()
    workers_cfm.get_container_names.return_value = {"long-worker": "fm__mybench__long-worker"}
    workers_dc = MagicMock()
    workers_dc.compose.exec.return_value = SimpleNamespace(exit_code=0, combined=["Python 3.12.14"])
    bench = _bench(tmp_path, workers=SimpleNamespace(compose_file_manager=workers_cfm, docker_client=workers_dc))
    bench.bench_config.python_version = "3.14"
    bench.docker_client.compose.exec.return_value = SimpleNamespace(exit_code=0, combined=["Python 3.14.2"])

    leftovers = check_leftovers(bench, lock_held_by_caller=True)

    assert leftovers.python_split == ("3.14.2", "3.12.14")


def test_warn_names_the_restart_command_for_a_python_runtime_split(tmp_path):
    output = MagicMock()
    warn_leftovers = BenchLeftovers(python_split=("3.14.2", "3.12.14"))
    from frappe_manager.site_manager.modules.leftovers import warn

    warn(_bench(tmp_path), output, warn_leftovers)
    message = output.warning.call_args.args[0]
    assert f"fmx restart {BENCH}" in message
    assert "web 3.14.2, workers 3.12.14" in message


# --------------------------------------------------------------------------- maintenance_abandoned


def _write_was_running_marker(bench_path, running=True):
    (bench_path / ".fm-migrate-was-running").write_text(json.dumps({"running": running}))


def test_maintenance_abandoned_true_when_marker_fragment_and_health_all_agree(tmp_path):
    """The full join: fmx's own fragment is up, the marker proves a migration raised it, and
    the bench answers again -- nothing else can ever satisfy all three at once."""
    bench = _bench(tmp_path)
    bench.running = True
    _write_was_running_marker(tmp_path)
    with (
        patch("frappe_manager.commands.maintenance._helpers._bench_domains", return_value=(["a.test"], {}, ["a.test"])),
        patch("frappe_manager.commands.maintenance._helpers.conf_state", return_value=True),
    ):
        assert check_leftovers(bench, lock_held_by_caller=True).maintenance_abandoned is True


def test_maintenance_abandoned_false_without_the_marker_even_though_a_page_is_up(tmp_path):
    """An operator's own page: no marker was ever written for it, so it must never be read as
    fmx's to clear -- the rule this whole feature exists to never weaken."""
    bench = _bench(tmp_path)
    bench.running = True
    with (
        patch("frappe_manager.commands.maintenance._helpers._bench_domains", return_value=(["a.test"], {}, ["a.test"])),
        patch("frappe_manager.commands.maintenance._helpers.conf_state", return_value=True),
    ):
        assert check_leftovers(bench, lock_held_by_caller=True).maintenance_abandoned is False


def test_maintenance_abandoned_false_while_the_bench_is_still_down(tmp_path):
    """A genuinely halted run: marker present, page up, bench not answering -- left up exactly
    as today, because there is nothing yet for the page to stop protecting."""
    bench = _bench(tmp_path)
    bench.running = False
    _write_was_running_marker(tmp_path)
    with (
        patch("frappe_manager.commands.maintenance._helpers._bench_domains", return_value=(["a.test"], {}, ["a.test"])),
        patch("frappe_manager.commands.maintenance._helpers.conf_state", return_value=True),
    ):
        assert check_leftovers(bench, lock_held_by_caller=True).maintenance_abandoned is False


def test_maintenance_abandoned_false_when_no_fragment_is_actually_active(tmp_path):
    bench = _bench(tmp_path)
    bench.running = True
    _write_was_running_marker(tmp_path)
    with (
        patch("frappe_manager.commands.maintenance._helpers._bench_domains", return_value=(["a.test"], {}, ["a.test"])),
        patch("frappe_manager.commands.maintenance._helpers.conf_state", return_value=False),
    ):
        assert check_leftovers(bench, lock_held_by_caller=True).maintenance_abandoned is False


def test_check_and_warn_clears_the_abandoned_page_automatically_and_prints_no_warning(tmp_path):
    bench = _bench(tmp_path)
    bench.running = True
    bench.docker_client.compose.exec.side_effect = RuntimeError("not suspended")
    _write_was_running_marker(tmp_path)
    output = MagicMock()
    with (
        patch("frappe_manager.commands.maintenance._helpers._bench_domains", return_value=(["a.test"], {}, ["a.test"])),
        patch("frappe_manager.commands.maintenance._helpers.conf_state", return_value=True),
        patch(
            "frappe_manager.site_manager.modules.leftovers.clear_abandoned_maintenance_page",
            return_value=["a.test"],
        ) as clear,
    ):
        leftovers = check_and_warn(bench, output, lock_held_by_caller=True)
    clear.assert_called_once_with(BENCH, output)
    assert leftovers.maintenance_abandoned is False
    output.warning.assert_not_called()


def test_check_and_warn_still_warns_when_the_repair_itself_clears_nothing(tmp_path):
    """A failed reload or a race that already cleared it: the flag stays set so the operator
    still gets a command to run by hand, rather than silence."""
    bench = _bench(tmp_path)
    bench.running = True
    _write_was_running_marker(tmp_path)
    output = MagicMock()
    with (
        patch("frappe_manager.commands.maintenance._helpers._bench_domains", return_value=(["a.test"], {}, ["a.test"])),
        patch("frappe_manager.commands.maintenance._helpers.conf_state", return_value=True),
        patch(
            "frappe_manager.site_manager.modules.leftovers.clear_abandoned_maintenance_page",
            return_value=[],
        ),
    ):
        leftovers = check_and_warn(bench, output, lock_held_by_caller=True)
    assert leftovers.maintenance_abandoned is True
    message = output.warning.call_args.args[0]
    assert f"fmx maintenance disable {BENCH}" in message


def test_clear_abandoned_maintenance_page_is_a_no_op_when_nothing_is_active(tmp_path):
    """Defense in depth: even called directly, it re-checks `conf_state` itself rather than
    trust a caller's own finding, so a stale call never reloads nginx for nothing."""
    output = MagicMock()
    with (
        patch("frappe_manager.commands.maintenance._helpers._bench_domains", return_value=(["a.test"], {}, ["a.test"])),
        patch("frappe_manager.commands.maintenance._helpers.clear_maintenance_fragments", return_value=[]) as clear_frags,
        patch("frappe_manager.services_manager.services.ServicesManager.init", lambda self: None),
    ):
        disabled = clear_abandoned_maintenance_page(BENCH, output)
    clear_frags.assert_called_once()
    assert disabled == []
    output.effect.assert_not_called()


# ----------------------------------------------------- flow daemon claimed but not running


def _flow_bench(tmp_path, *, manager, program: bool, volume: bool = True):
    """A bench whose common_site_config names `manager` as the flow manager, with or without a
    supervisor program rendered to actually be it."""
    sites = _sites_dir(tmp_path)
    config = {} if manager is None else {"flow_server_manager": manager}
    (sites / "common_site_config.json").write_text(json.dumps(config))
    conf_dir = tmp_path / "workspace" / "frappe-bench" / "config"
    conf_dir.mkdir(parents=True, exist_ok=True)
    body = "[program:mybench-frappe-web]\n"
    if program:
        body += "[program:mybench-frappe-flow-server]\ncommand=bench flow-server serve\n"
    (conf_dir / "web.fm.supervisor.conf").write_text(body)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  frappe:\n    volumes:\n      - fm-flow:/workspace/frappe-bench/flow-server\n" if volume else "services:\n  frappe: {}\n")
    cfm, dc = _compose(compose_path=compose)
    bench = _bench(tmp_path, compose=(cfm, dc))
    bench.docker_client.compose.exec.side_effect = RuntimeError("exit 1")
    return bench


def test_a_claimed_flow_daemon_with_no_program_is_reported(tmp_path):
    """The state that leaves NOTHING running it: the key stops frappe forking its own copy, and
    no supervisor program was rendered to take over. Measured on a real bench upgraded to frappe
    16 whose confs predate the program -- key set, no program, zero flow processes, no error."""
    bench = _flow_bench(tmp_path, manager="supervisor", program=False)

    assert check_leftovers(bench, lock_held_by_caller=True).flow_server_unmanaged == "restart"


def test_a_claimed_flow_daemon_with_its_program_is_not_reported(tmp_path):
    bench = _flow_bench(tmp_path, manager="supervisor", program=True)

    assert check_leftovers(bench, lock_held_by_caller=True).flow_server_unmanaged is None


def test_a_bench_fmx_never_claimed_is_not_reported(tmp_path):
    """`flow_server = false` leaves the key absent, so frappe runs its own fork and nothing is
    wrong -- reporting it would nag every bench that opted out."""
    bench = _flow_bench(tmp_path, manager=None, program=False)

    assert check_leftovers(bench, lock_held_by_caller=True).flow_server_unmanaged is None


def test_the_warning_names_the_command_that_fixes_it(tmp_path):
    output = MagicMock()
    check_and_warn(_flow_bench(tmp_path, manager="supervisor", program=False), output, lock_held_by_caller=True)

    said = " ".join(str(call.args[0]) for call in output.warning.call_args_list)
    assert "AI agent daemon" in said
    assert f"fmx restart {BENCH}" in said


def test_a_bench_without_the_runtime_volume_is_told_to_migrate(tmp_path):
    """A restart renders the program and never adds a volume: compose generation applies env,
    labels and users onto the file on disk and never re-renders from the template. Starting the
    daemon without `fm-flow` crash-loops on macOS (B262), so the only honest answer there is
    migrate, which adds both."""
    bench = _flow_bench(tmp_path, manager="supervisor", program=False, volume=False)

    assert check_leftovers(bench, lock_held_by_caller=True).flow_server_unmanaged == "migrate"


def test_the_warning_names_migrate_when_the_volume_is_missing(tmp_path):
    output = MagicMock()
    bench = _flow_bench(tmp_path, manager="supervisor", program=False, volume=False)

    check_and_warn(bench, output, lock_held_by_caller=True)

    said = " ".join(str(call.args[0]) for call in output.warning.call_args_list)
    assert f"fmx migrate {BENCH}" in said
    assert f"fmx restart {BENCH}" not in said
