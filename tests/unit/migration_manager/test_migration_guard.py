"""`migration_guard` (B133): both migrate tiers drain running benches and raise fmx's own
maintenance page before touching them, and resolve each page once the guarded block ends.
"""

from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import typer

from frappe_manager.docker.compose_exceptions import ComposeFileException
from frappe_manager.migration_manager import migration_guard as guard_mod
from frappe_manager.migration_manager.migration_guard import _bench_is_running, migration_guard

BENCHES_DIR = Path("/benches")


def _out():
    return MagicMock()


def _bench_factory(running: dict):
    """A `MigrationBench(name, path, output=...)` stand-in whose `.running` reads live off
    RUNNING, so a test can flip a bench's state between entering and leaving the guard. A
    RUNNING value that is an exception instance makes `.running` raise it instead, standing in
    for a corrupt compose file or similar unreadable status."""

    class _RaisingBench:
        def __init__(self, exc: Exception):
            self._exc = exc

        @property
        def running(self):
            raise self._exc

    def factory(name, path, output=None):
        value = running.get(name, False)
        if isinstance(value, Exception):
            return _RaisingBench(value)
        return MagicMock(running=value)

    return factory


@contextmanager
def _patched(
    *,
    running: dict,
    domains_by_bench: dict | None = None,
    already_in_maintenance: set | None = None,
    rq_suspended_impl=None,
):
    """Stub every external seam `migration_guard` reaches into: the cheap running-check, the
    services/bench/orchestrator trio, and the maintenance fragment helpers. Returns the mocks a
    test asserts against."""
    domains_by_bench = domains_by_bench or {name: [name] for name in running}
    already_in_maintenance = already_in_maintenance or set()

    def fake_bench_domains(name):
        domains = domains_by_bench[name]
        return domains, dict.fromkeys(domains, False), domains

    def fake_conf_state(dropins, domain):
        return domain in already_in_maintenance

    write_fragments = MagicMock()
    clear_fragments = MagicMock(side_effect=lambda dropins, domains: list(domains))
    proxy_paths = MagicMock(return_value=(MagicMock(), "DROPINS", "HOST_DIR", "CONTAINER_DIR"))
    services_cls = MagicMock()
    services_cls.return_value.init = MagicMock()
    bench_cls = MagicMock()
    orchestrator_cls = MagicMock()

    rq_suspended_mock = MagicMock(side_effect=rq_suspended_impl) if rq_suspended_impl else MagicMock(
        side_effect=lambda *a, **k: _noop_cm()
    )

    with (
        patch.object(guard_mod, "MigrationBench", side_effect=_bench_factory(running)),
        patch.object(guard_mod, "rq_suspended", rq_suspended_mock),
        patch("frappe_manager.commands.maintenance._helpers._bench_domains", side_effect=fake_bench_domains),
        patch("frappe_manager.commands.maintenance._helpers.conf_state", side_effect=fake_conf_state),
        patch("frappe_manager.commands.maintenance._helpers.proxy_paths", proxy_paths),
        patch("frappe_manager.commands.maintenance._helpers.write_maintenance_fragments", write_fragments),
        patch("frappe_manager.commands.maintenance._helpers.clear_maintenance_fragments", clear_fragments),
        patch("frappe_manager.services_manager.services.ServicesManager", services_cls),
        patch("frappe_manager.site_manager.site.Bench", bench_cls),
        patch("frappe_manager.site_manager.modules.deploy_orchestrator.DeployOrchestrator", orchestrator_cls),
    ):
        yield {
            "write": write_fragments,
            "clear": clear_fragments,
            "rq_suspended": rq_suspended_mock,
            "orchestrator_cls": orchestrator_cls,
            "services_cls": services_cls,
            "bench_cls": bench_cls,
        }


@contextmanager
def _noop_cm():
    yield


def _real_drain_timeout_orchestrator():
    """A `DeployOrchestrator` double that reaches the REAL `rq_suspended`/`drain_gate` and times
    out through it, so the timeout message (naming --no-drain) is the real one, not a stand-in."""
    orchestrator = MagicMock()
    orchestrator.rq_already_suspended.return_value = False
    orchestrator.drain_workers.return_value = False
    orchestrator.workers_config.drain_timeout = 300
    return orchestrator


# --- drain ------------------------------------------------------------------- #
def test_a_drain_timeout_stops_the_run_with_nothing_changed_and_names_no_drain():
    out = _out()
    with (
        patch.object(guard_mod, "MigrationBench", side_effect=_bench_factory({"a": True})),
        patch("frappe_manager.commands.maintenance._helpers._bench_domains", return_value=(["a"], {"a": False}, ["a"])),
        patch("frappe_manager.commands.maintenance._helpers.conf_state", return_value=False),
        patch("frappe_manager.commands.maintenance._helpers.proxy_paths", return_value=(MagicMock(), "DROPINS", "H", "C")),
        patch("frappe_manager.commands.maintenance._helpers.write_maintenance_fragments") as write_fragments,
        patch("frappe_manager.commands.maintenance._helpers.clear_maintenance_fragments") as clear_fragments,
        patch("frappe_manager.services_manager.services.ServicesManager"),
        patch("frappe_manager.site_manager.site.Bench"),
        patch(
            "frappe_manager.site_manager.modules.deploy_orchestrator.DeployOrchestrator",
            return_value=_real_drain_timeout_orchestrator(),
        ),
    ):
        ran = False
        with pytest.raises(typer.Exit), migration_guard(
            ["a"], drain=True, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR
        ):
            ran = True

        assert not ran, "the body must never run once a drain times out"
        write_fragments.assert_called_once()
        # Nothing changed: the page this call itself raised comes straight back down.
        clear_fragments.assert_called_once()
        assert "--no-drain" in str(out.display_error.call_args)


def test_no_drain_skips_the_wait_entirely():
    out = _out()
    with _patched(running={"a": True}) as mocks:
        with migration_guard(["a"], drain=False, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
            pass
        mocks["rq_suspended"].assert_not_called()
        mocks["orchestrator_cls"].assert_not_called()
        # Maintenance is independent of drain, and the bench answers again on the way out.
        mocks["write"].assert_called_once()
        mocks["clear"].assert_called_once()


# --- maintenance page --------------------------------------------------------- #
def test_the_page_is_raised_only_for_running_benches():
    out = _out()
    with _patched(running={"a": True, "b": False}) as mocks:
        with migration_guard(["a", "b"], drain=False, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
            pass
        mocks["write"].assert_called_once()
        assert mocks["write"].call_args.args[0] == "a"


def test_a_page_the_operator_raised_is_left_alone():
    out = _out()
    with _patched(running={"a": True}, already_in_maintenance={"a"}) as mocks:
        with migration_guard(["a"], drain=False, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
            pass
        mocks["write"].assert_not_called()
        mocks["clear"].assert_not_called()


def test_a_halted_run_leaves_the_page_up(monkeypatch):
    out = _out()
    running = {"a": True}
    with _patched(running=running) as mocks:
        with migration_guard(["a"], drain=False, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
            # The migration stopped with the bench down: simulate that between entry and exit.
            running["a"] = False

        mocks["write"].assert_called_once()
        mocks["clear"].assert_not_called()
        assert "maintenance" in str(out.warning.call_args).lower()
        assert "a" in str(out.warning.call_args)


def test_a_clean_run_lowers_the_page_immediately():
    out = _out()
    with _patched(running={"a": True}) as mocks:
        with migration_guard(["a"], drain=False, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
            pass
        mocks["clear"].assert_called_once()
        out.warning.assert_not_called()


def test_a_clean_run_reports_honestly_when_the_proxy_does_not_reload():
    """_lower_page must not claim the page is down when nginx never reloaded: right after a
    FAILED migration the proxy is the likeliest thing to be down, so claiming success here is
    exactly how the benches stay dark while the run says it put them back."""
    out = _out()
    with _patched(running={"a": True}) as mocks:
        mocks["services_cls"].return_value.nginx_controller.reload.return_value = False
        with migration_guard(["a"], drain=False, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
            pass
        mocks["clear"].assert_called_once()
        out.effect.assert_not_called()
        assert "did not reload" in str(out.warning.call_args)
        assert "a" in str(out.warning.call_args)


def test_a_refusal_lowers_every_page_it_raised_and_leaves_a_pre_existing_one_alone():
    """The disk-too-small gate (and any other mid-run refusal) raises an exception out of the
    guarded block with every targeted bench never actually stopped -- the same shape as a clean
    run, just unsuccessful. The guard cannot special-case "refusal" by catching anything (the
    body's exception is the caller's to handle), so this pins the only signal it actually has:
    a bench still running when the block ends means its page comes straight back down, exactly
    as a halt (bench left down) must NOT.
    """
    out = _out()
    with _patched(running={"a": True, "b": True}, already_in_maintenance={"b"}) as mocks:
        with pytest.raises(RuntimeError):
            with migration_guard(
                ["a", "b"], drain=False, maintenance=True, action="services migrate", output=out, benches_dir=BENCHES_DIR
            ):
                # Nothing in the body ever reached a bench: both are still running when it
                # gives up, the same as a disk-gate refusal that failed before touching anything.
                raise RuntimeError("not enough disk space")

        # "a" is this run's own page: raised, then lowered because "a" never went down.
        mocks["write"].assert_called_once()
        assert mocks["write"].call_args.args[0] == "a"
        mocks["clear"].assert_called_once()
        assert mocks["clear"].call_args.args[1] == ["a"]
        # "b" was already in maintenance before this run started: never written, never cleared.
        out.warning.assert_not_called()


def test_a_genuine_halt_names_the_disable_command_for_the_bench_left_up():
    """A halt is not a refusal: something ran and stopped with the bench down, so the page
    MUST stay up, and the operator is told the one command that takes it back down."""
    out = _out()
    running = {"a": True}
    with _patched(running=running) as mocks:
        with migration_guard(["a"], drain=False, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
            running["a"] = False

        mocks["clear"].assert_not_called()
        assert "fmx maintenance disable a" in str(out.warning.call_args)


def test_no_benches_or_nothing_enabled_is_a_pure_no_op():
    out = _out()
    ran = False
    with migration_guard([], drain=True, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
        ran = True
    assert ran

    ran = False
    with migration_guard(["a"], drain=False, maintenance=False, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
        ran = True
    assert ran


# --- unreadable status (B133 safety net must not fail open) ------------------ #
def test_unreadable_status_is_never_a_confirmed_false():
    """`_bench_is_running` reports a status it could not read as `None`, never `False`: both
    call sites in `migration_guard` only skip-the-guard / lower-the-page on a confirmed `False`
    or `True` respectively, so `None` must come back, not the "nothing to guard" value, and the
    reason must reach the operator rather than vanish."""
    out = _out()
    with patch.object(guard_mod, "MigrationBench", side_effect=_bench_factory({"a": ComposeFileException("docker-compose.yml has no usable 'services' section")})):
        assert _bench_is_running("a", BENCHES_DIR, out) is None

    assert "a" in str(out.warning.call_args)
    assert "could not read bench status" in str(out.warning.call_args)


def test_a_genuinely_missing_bench_is_not_run_through_the_unreadable_path():
    """A clean `False` (no exception) still reads as not-running and stays silent: the
    conservative branch is for status fmx could NOT read, not a blanket override."""
    out = _out()
    with patch.object(guard_mod, "MigrationBench", side_effect=_bench_factory({"a": False})):
        assert _bench_is_running("a", BENCHES_DIR, out) is False
    out.warning.assert_not_called()


def test_an_unreadable_bench_still_gets_the_maintenance_page():
    """The actual B133 defect: a bench whose status could not be read used to hit `continue` and
    skip the page entirely. It must now be paged like any other running bench."""
    out = _out()
    exc = ComposeFileException("corrupt compose file")
    with _patched(running={"a": exc}) as mocks:
        with migration_guard(["a"], drain=False, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
            pass
        mocks["write"].assert_called_once()
        assert mocks["write"].call_args.args[0] == "a"
        assert "could not read bench status" in str(out.warning.call_args_list[0])


def test_drain_setup_failure_on_an_unreadable_bench_warns_and_does_not_abort_the_run():
    """`Bench.get_object` hits the same corrupt compose file `_bench_is_running` already warned
    about. That must not crash the whole migration: it is reported and this one bench's drain is
    skipped, while a healthy sibling bench is still drained normally."""
    out = _out()
    exc = ComposeFileException("corrupt compose file")
    with _patched(running={"a": exc, "b": True}) as mocks:
        mocks["bench_cls"].get_object.side_effect = [exc, MagicMock()]
        ran = False
        with migration_guard(
            ["a", "b"], drain=True, maintenance=False, action="bench migrate", output=out, benches_dir=BENCHES_DIR
        ):
            ran = True

        assert ran, "one bench's unreadable compose file must not abort the whole run"
        assert mocks["bench_cls"].get_object.call_count == 2
        mocks["orchestrator_cls"].assert_called_once()  # only for "b", "a" gave up before construction
        mocks["rq_suspended"].assert_called_once()
        warnings = [str(call) for call in out.warning.call_args_list]
        assert any("could not set up the RQ drain" in w and "a" in w for w in warnings)


def test_a_halted_run_with_an_unreadable_exit_status_leaves_the_page_up():
    """The exit check reuses `_bench_is_running`: a status it cannot read when the run ends must
    read as still running (page stays up), the same conservative default as on entry -- dropping
    a page fmx cannot confirm is safe would be the exact failure this whole fix closes."""
    out = _out()
    running: dict = {"a": True}
    with _patched(running=running) as mocks:
        with migration_guard(["a"], drain=False, maintenance=True, action="bench migrate", output=out, benches_dir=BENCHES_DIR):
            running["a"] = ComposeFileException("corrupt compose file")

        mocks["clear"].assert_not_called()
        assert "fmx maintenance disable a" in str(out.warning.call_args)
        # The page outlives the run because the state could not be READ, not because the run
        # halted: an operator told the wrong one of those goes looking for a failure that did
        # not happen, on a bench that is meanwhile serving 503.
        assert "could not be read" in str(out.warning.call_args)


def test_a_folder_rename_inside_the_guard_still_lowers_the_page(tmp_path):
    """The 1.0.0 services migration renames ~/frappe/sites to ~/frappe/benches INSIDE the guarded
    block. Probing the entry path afterwards finds no compose file, reads a running bench as
    down, and strands the maintenance page over a site that served the whole time -- measured on
    a real upgrade, hours later."""
    legacy, new = tmp_path / "sites", tmp_path / "benches"
    legacy.mkdir()
    out = _out()

    def path_aware(name, path, output=None):
        return MagicMock(running=path.parent == (new if new.is_dir() else legacy))

    with (
        patch.object(guard_mod, "CLI_DIR", tmp_path),
        patch.object(guard_mod, "CLI_LEGACY_BENCHES_DIRECTORY", legacy),
        patch.object(guard_mod, "CLI_BENCHES_DIRECTORY", legacy),
        _patched(running={"a": True}) as mocks,
        patch.object(guard_mod, "MigrationBench", side_effect=path_aware),
    ):
        with migration_guard(["a"], drain=False, maintenance=True, action="services migrate", output=out, benches_dir=legacy):
            legacy.rename(new)

        mocks["clear"].assert_called_once()
        assert not any("maintenance disable" in str(call) for call in out.warning.call_args_list)


def test_a_caller_with_its_own_benches_directory_keeps_it(tmp_path):
    """Only the two paths a rename can move are re-resolved; anything else is the caller's own."""
    assert guard_mod._current_benches_dir(tmp_path / "elsewhere") == tmp_path / "elsewhere"
