"""`fmx jobs pause`/`fmx jobs resume`: an explicit, recorded RQ suspend/resume, independent of the
`[workers].drain` bench default every automatic drain-before-cycle command (`restart`, `stop`,
`update`, `apps add`) reads instead.

What is pinned here:

* `pause` prints how many jobs are running, drains (suspend + wait), then records
  `[jobs].paused_at` and reports the exact remedy line (`fmx jobs resume BENCH`);
* a drain timeout or an undrainable queue leaves nothing recorded;
* `--no-drain` suspends immediately with no wait, warning that in-flight jobs keep going;
* pausing an already-paused, already-recorded bench is a no-op that says so and exits 0;
* `resume` lifts both a recorded pause and an unrecorded (leftover) one, clears the record, and
  refuses outright on a parked bench, naming all three ways out of the park;
* an already-running bench's `resume` is a no-op that says so and exits 0, UNLESS `[jobs].paused_at`
  is still recorded -- then it clears the stale record and says so instead;
* `--json` reports `drained` (false under `--no-drain`), the worker services stopped and
  `in_flight` (omitted unless a drain confirmed the queue idle); `resume --json` reports whether
  the pause it lifted was recorded or a leftover, and whether it cleared a pause record.
"""

from contextlib import contextmanager
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.jobs.pause import pause
from frappe_manager.commands.jobs.resume import resume

runner = CliRunner()


@pytest.fixture
def cli(tmp_path):
    app = typer.Typer()

    @app.callback()
    def _root(ctx: typer.Context):
        ctx.obj = {"services": MagicMock(), "verbose": False}

    app.command("pause")(pause)
    app.command("resume")(resume)

    benches = tmp_path / "sites"
    (benches / "x.localhost").mkdir(parents=True)
    with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches):
        yield app


@contextmanager
def wired_pause():
    bench = MagicMock()
    bench.name = "x.localhost"
    bench.bench_config.jobs = None
    bench.bench_config.redis = None
    bench.workers.compose_file_manager.exists.return_value = True
    bench.workers.compose_file_manager.get_services_list.return_value = ["workers-default", "workers-schedule"]

    orchestrator = MagicMock()
    orchestrator.rq_already_suspended.return_value = False
    orchestrator.workers_config.drain_timeout = 300

    with (
        patch("frappe_manager.commands.jobs.pause.Bench") as bench_cls,
        patch("frappe_manager.commands.jobs.pause.check_bench_migration_required"),
        patch("frappe_manager.commands.jobs.pause.DeployOrchestrator", return_value=orchestrator),
        patch("frappe_manager.commands.jobs.pause.drain_gate", return_value=True) as drain_gate_mock,
        patch("frappe_manager.commands.jobs.pause.redis_queue_depth", return_value=None),
    ):
        bench_cls.get_object.return_value = bench
        yield bench, orchestrator, drain_gate_mock


@contextmanager
def wired_resume():
    bench = MagicMock()
    bench.name = "x.localhost"
    bench.bench_config.jobs = None
    bench.bench_config.deployments = SimpleNamespace(in_progress=None)

    orchestrator = MagicMock()
    orchestrator.rq_already_suspended.return_value = True

    with (
        patch("frappe_manager.commands.jobs.resume.Bench") as bench_cls,
        patch("frappe_manager.commands.jobs.resume.check_bench_migration_required"),
        patch("frappe_manager.commands.jobs.resume.DeployOrchestrator", return_value=orchestrator) as orch_cls,
    ):
        bench_cls.get_object.return_value = bench
        yield bench, orchestrator, orch_cls


@pytest.mark.timeout(15)
def test_pause_drains_then_records_and_names_the_resume_command(cli):
    with wired_pause() as (bench, orchestrator, drain_gate_mock):
        result = runner.invoke(cli, ["pause", "x.localhost"])

    assert result.exit_code == 0, result.output
    assert drain_gate_mock.call_args.kwargs == {"action": "pause"}
    assert bench.bench_config.jobs.paused_at
    bench.save_bench_config.assert_called_once_with(print_message=False)
    assert "Paused background jobs on x.localhost; nothing new starts until 'fmx jobs resume x.localhost'" in " ".join(
        result.output.split()
    )


@pytest.mark.timeout(15)
def test_pause_prints_the_running_job_count_before_draining(cli):
    with (
        wired_pause() as (bench, orchestrator, drain_gate_mock),
        patch("frappe_manager.commands.jobs.pause.redis_queue_depth", return_value=(0, 2)),
    ):
        result = runner.invoke(cli, ["pause", "x.localhost"])

    assert result.exit_code == 0, result.output
    assert "Waiting for 2 running job(s) to finish" in result.output


@pytest.mark.timeout(15)
def test_pause_already_paused_and_recorded_says_so_and_exits_0(cli):
    with wired_pause() as (bench, orchestrator, drain_gate_mock):
        bench.bench_config.jobs = SimpleNamespace(paused_at="2026-12-01T10:00:00+00:00")
        orchestrator.rq_already_suspended.return_value = True
        result = runner.invoke(cli, ["pause", "x.localhost"])

    assert result.exit_code == 0, result.output
    assert "already paused" in result.output
    drain_gate_mock.assert_not_called()
    bench.save_bench_config.assert_not_called()


@pytest.mark.timeout(15)
def test_a_drain_timeout_records_nothing_and_exits_1(cli):
    with wired_pause() as (bench, orchestrator, drain_gate_mock):
        drain_gate_mock.side_effect = typer.Exit(1)
        result = runner.invoke(cli, ["pause", "x.localhost"])

    assert result.exit_code == 1
    bench.save_bench_config.assert_not_called()


@pytest.mark.timeout(15)
def test_an_undrainable_queue_records_nothing_and_exits_1(cli):
    """`drain_gate` returning False (DrainUnavailable, no exception) means nothing was actually
    suspended -- recording a pause here would claim one that never happened."""
    with wired_pause() as (bench, orchestrator, drain_gate_mock):
        drain_gate_mock.return_value = False
        result = runner.invoke(cli, ["pause", "x.localhost"])

    assert result.exit_code == 1
    assert "Could not pause background jobs" in result.output
    bench.save_bench_config.assert_not_called()


@pytest.mark.timeout(15)
def test_no_drain_suspends_immediately_without_the_gate(cli):
    with wired_pause() as (bench, orchestrator, drain_gate_mock):
        result = runner.invoke(cli, ["pause", "x.localhost", "--no-drain"])

    assert result.exit_code == 0, result.output
    drain_gate_mock.assert_not_called()
    orchestrator.suspend_workers_now.assert_called_once_with()
    assert "WITHOUT waiting" in result.output
    assert bench.bench_config.jobs.paused_at
    bench.save_bench_config.assert_called_once_with(print_message=False)


@pytest.mark.timeout(15)
def test_resume_lifts_a_recorded_pause(cli):
    with wired_resume() as (bench, orchestrator, orch_cls):
        bench.bench_config.jobs = SimpleNamespace(paused_at="2026-12-01T10:00:00+00:00")
        result = runner.invoke(cli, ["resume", "x.localhost"])

    assert result.exit_code == 0, result.output
    orchestrator.resume_workers.assert_called_once_with()
    assert bench.bench_config.jobs.paused_at is None
    bench.save_bench_config.assert_called_once_with(print_message=False)
    assert "Resumed background jobs on x.localhost" in result.output


@pytest.mark.timeout(15)
def test_resume_lifts_an_unrecorded_pause(cli):
    """A leftover suspend with no `fmx jobs pause` record is lifted the same way."""
    with wired_resume() as (bench, orchestrator, orch_cls):
        result = runner.invoke(cli, ["resume", "x.localhost"])

    assert result.exit_code == 0, result.output
    orchestrator.resume_workers.assert_called_once_with()
    assert "Resumed background jobs on x.localhost" in result.output


@pytest.mark.timeout(15)
def test_resume_when_not_paused_says_so_and_exits_0(cli):
    with wired_resume() as (bench, orchestrator, orch_cls):
        orchestrator.rq_already_suspended.return_value = False
        result = runner.invoke(cli, ["resume", "x.localhost"])

    assert result.exit_code == 0, result.output
    orchestrator.resume_workers.assert_not_called()
    assert "Background jobs on x.localhost are not paused" in result.output


@pytest.mark.timeout(15)
def test_resume_clears_a_stale_pause_record_when_redis_was_never_suspended(cli):
    """`[jobs].paused_at` recorded but redis is not suspended (e.g. a crashed `pause` mid-drain,
    or an operator clearing the queue by hand): the record is stale, not a real hold, and must
    not keep suppressing the leftovers probe forever."""
    with wired_resume() as (bench, orchestrator, orch_cls):
        orchestrator.rq_already_suspended.return_value = False
        bench.bench_config.jobs = SimpleNamespace(paused_at="2026-12-01T10:00:00+00:00")
        result = runner.invoke(cli, ["resume", "x.localhost"])

    assert result.exit_code == 0, result.output
    orchestrator.resume_workers.assert_not_called()
    assert bench.bench_config.jobs.paused_at is None
    bench.save_bench_config.assert_called_once_with(print_message=False)
    assert "Background jobs on x.localhost were already running; cleared the pause record" in result.output


@pytest.mark.timeout(15)
def test_resume_refuses_when_a_switch_is_parked(cli):
    with wired_resume() as (bench, orchestrator, orch_cls):
        bench.bench_config.deployments = SimpleNamespace(in_progress=SimpleNamespace(app_image="local/x:v2"))
        result = runner.invoke(cli, ["resume", "x.localhost"])

    assert result.exit_code == 1
    assert (
        "x.localhost has a switch parked: its jobs stay paused until you finish it, go back "
        "(fmx switch x.localhost --previous --restore-db), or accept it (fmx switch x.localhost --dismiss)."
        in " ".join(result.output.split())
    )
    orch_cls.assert_not_called()


def _json_result(output_text: str) -> dict:
    """The one JSON document on stdout, after whatever prose the command also printed."""
    start = output_text.index("{")
    return json.JSONDecoder().raw_decode(output_text[start:])[0]["result"]


@pytest.mark.timeout(15)
def test_pause_json_reports_drained_true_for_a_plain_pause(cli):
    """The next command's go/no-go signal: a plain pause waited for in-flight jobs."""
    with wired_pause() as (bench, orchestrator, drain_gate_mock):
        result = runner.invoke(cli, ["pause", "x.localhost", "--json"])

    assert result.exit_code == 0, result.output
    payload = _json_result(result.output)
    assert payload["drained"] is True
    assert payload["in_flight"] == 0
    assert payload["workers"] == ["workers-default", "workers-schedule"]
    assert payload["paused_at"] == bench.bench_config.jobs.paused_at


@pytest.mark.timeout(15)
def test_pause_json_reports_drained_false_for_no_drain(cli):
    """`--no-drain` means in-flight work was never confirmed idle: `in_flight` must not be
    guessed at zero, so it is left out rather than reported."""
    with wired_pause() as (bench, orchestrator, drain_gate_mock):
        result = runner.invoke(cli, ["pause", "x.localhost", "--no-drain", "--json"])

    assert result.exit_code == 0, result.output
    payload = _json_result(result.output)
    assert payload["drained"] is False
    assert "in_flight" not in payload


@pytest.mark.timeout(15)
def test_pause_json_answers_an_already_paused_bench_instead_of_printing_nothing(cli):
    """Empty stdout on a `--json` run is indistinguishable from a command that printed nothing,
    and "already paused" is the very state the caller is asking about. `drained` is absent
    because nothing was drained on this call."""
    with wired_pause() as (bench, orchestrator, _drain_gate):
        bench.bench_config.jobs = SimpleNamespace(paused_at="2026-12-01T10:00:00+00:00")
        orchestrator.rq_already_suspended.return_value = True
        result = runner.invoke(cli, ["pause", "x.localhost", "--json"])

    assert result.exit_code == 0, result.output
    payload = _json_result(result.output)
    assert payload == {"paused_at": "2026-12-01T10:00:00+00:00", "already_paused": True}


@pytest.mark.timeout(15)
def test_resume_json_answers_a_bench_that_was_never_paused(cli):
    """Same contract from the other side: nothing to resume is an answer, not silence."""
    with wired_resume() as (bench, orchestrator, _orch_cls):
        orchestrator.rq_already_suspended.return_value = False
        result = runner.invoke(cli, ["resume", "x.localhost", "--json"])

    assert result.exit_code == 0, result.output
    assert _json_result(result.output) == {"resumed": False, "was_paused_by": None, "cleared_pause_record": False}


@pytest.mark.timeout(15)
def test_resume_json_reports_a_stale_pause_record_it_cleared(cli):
    """A run that found jobs already running but a record still set CHANGED something, and the
    payload must show it: `resumed` false is the same value as the do-nothing case."""
    with wired_resume() as (bench, orchestrator, _orch_cls):
        orchestrator.rq_already_suspended.return_value = False
        bench.bench_config.jobs = SimpleNamespace(paused_at="2026-12-01T10:00:00+00:00")
        result = runner.invoke(cli, ["resume", "x.localhost", "--json"])

    assert result.exit_code == 0, result.output
    assert _json_result(result.output) == {"resumed": False, "was_paused_by": None, "cleared_pause_record": True}


@pytest.mark.timeout(15)
def test_resume_json_distinguishes_recorded_pause_from_leftover(cli):
    """`was_paused_by` reuses the same recorded/leftover split the command already draws before
    clearing `[jobs].paused_at` -- a caller must not treat a killed command's stray suspend as a
    deliberate pause someone meant to resume."""
    with wired_resume() as (bench, orchestrator, orch_cls):
        bench.bench_config.jobs = SimpleNamespace(paused_at="2026-12-01T10:00:00+00:00")
        result = runner.invoke(cli, ["resume", "x.localhost", "--json"])

    assert result.exit_code == 0, result.output
    assert _json_result(result.output) == {
        "resumed": True,
        "was_paused_by": "recorded",
        "cleared_pause_record": True,
    }

    with wired_resume() as (bench, orchestrator, orch_cls):
        result = runner.invoke(cli, ["resume", "x.localhost", "--json"])

    assert result.exit_code == 0, result.output
    assert _json_result(result.output) == {
        "resumed": True,
        "was_paused_by": "leftover",
        "cleared_pause_record": False,
    }
