"""Leftover detection (jobs paused, Frappe maintenance_mode, drifted containers) run once by
every bench-mutating command's lock, and read again by `fm info`/`fm list`.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from frappe_manager.site_manager.modules.leftovers import (
    BenchLeftovers,
    check_and_warn,
    check_leftovers,
    mismatch_label,
    mismatched_containers,
)
from frappe_manager.utils.process_lock import acquire, bench_lock_path

BENCH = "mybench"


def _compose(*, exists=True, container_names=None, hashes=None, labels=None):
    cfm = MagicMock()
    cfm.exists.return_value = exists
    cfm.get_container_names.return_value = {} if container_names is None else container_names
    docker_client = MagicMock()
    docker_client.compose.config_hash.return_value = {} if hashes is None else hashes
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
    assert check_leftovers(bench, lock_held_by_caller=True).jobs_paused is True


def test_jobs_suspended_false_when_the_exec_script_exits_nonzero(tmp_path):
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.side_effect = RuntimeError("exit 1")
    assert check_leftovers(bench, lock_held_by_caller=True).jobs_paused is False


def test_jobs_suspended_false_with_no_docker_client(tmp_path):
    bench = _bench(tmp_path)
    bench.docker_client = None
    assert check_leftovers(bench, lock_held_by_caller=True).jobs_paused is False


def test_a_recorded_pause_is_not_reported_as_a_leftover(tmp_path):
    """`[jobs].paused_at` -- set by `fmx jobs pause` -- means a suspended queue is deliberate,
    not a kill -9's leftover, even though an un-asked probe would still say "suspended"."""
    bench = _bench(tmp_path)
    bench.bench_config.jobs = SimpleNamespace(paused_at="2026-12-01T10:00:00+00:00")
    bench.docker_client.compose.exec.return_value = None
    leftovers = check_leftovers(bench, lock_held_by_caller=True)
    assert leftovers.jobs_paused is False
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
    assert leftovers.jobs_paused is False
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
        assert check_leftovers(bench, lock_held_by_caller=True).jobs_paused is True
    finally:
        handle.close()


def test_a_quick_reader_sees_jobs_paused_when_the_lock_is_free(tmp_path):
    bench = _bench(tmp_path)
    bench.docker_client.compose.exec.return_value = None
    assert check_leftovers(bench, lock_held_by_caller=False).jobs_paused is True


def test_a_quick_reader_is_suppressed_while_another_command_holds_the_lock(tmp_path):
    path = bench_lock_path(BENCH)
    handle = acquire(path, exclusive=True, holder="restart")
    try:
        bench = _bench(tmp_path)
        bench.docker_client.compose.exec.return_value = None
        leftovers = check_leftovers(bench, lock_held_by_caller=False)
        assert leftovers.jobs_paused is False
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
        parked=False, jobs_paused=False, maintenance_on=False, scheduler_paused=False, mismatched={}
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

    assert leftovers.jobs_paused is True
    output.warning.assert_called_once()


# --------------------------------------------------------------------------- warn() text


def test_warn_names_the_resume_command_for_paused_jobs(tmp_path):
    output = MagicMock()
    warn_leftovers = BenchLeftovers(jobs_paused=True)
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
