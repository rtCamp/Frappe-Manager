"""`fm create BENCH/SITE` adds a site to a bench that already exists and may be serving.

The ORDER is the content of this feature, and it is deliberately not the order a fresh create uses.
A create can bring routing up early because nothing is serving yet. Here the bench's other sites are
live, so the compose re-render and the nginx recreate go LAST, after the new site is known to work:
doing them first takes every existing site down for the duration of a `new-site` that may fail.

The other half is the failure path. A failed CREATE calls `remove_bench`, which here would destroy a
bench full of working sites because one addition failed.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import typer

from frappe_manager.commands.create import _add_site_to_bench
from frappe_manager.site_manager.bench_config import SiteConfig
from frappe_manager.site_manager.exceptions import BenchNotFoundError

BENCH = "shop"
FIRST = "shop.localhost"
SECOND = "b.example.com"


@pytest.fixture
def events() -> list[str]:
    return []


@pytest.fixture
def bench(events):
    """A bench already serving one site, with every outward call recorded in order."""
    b = MagicMock()
    b.name = BENCH
    b.path = MagicMock()
    b.bench_config = MagicMock()
    b.bench_config.sites = {FIRST: SiteConfig(database=None)}
    b.bench_config.site_creation = None
    b.bench_config.environment_type = SimpleNamespace(value="prod")
    b.bench_config.export_to_compose_inputs.return_value = {}
    b.bench_config.site_names = [FIRST, SECOND]

    b.site_manager.create_bench_site.side_effect = lambda **kw: events.append(f"new-site:{kw.get('site')}")
    b.app_manager.install_apps_to_site.side_effect = lambda site: events.append(f"install-apps:{site}")
    # One step now: `Bench.republish_site_map` re-renders compose from the recorded sites and
    # force-recreates nginx. What it does is pinned in test_site_map_publication.py; what matters
    # here is WHEN it runs.
    b.republish_site_map.side_effect = lambda: events.append("publish")
    b.save_bench_config.side_effect = lambda **_kw: events.append("save-config")
    return b


@pytest.fixture
def run(bench, monkeypatch):
    """Invoke the site-add with the bench above, and with output silenced."""
    # The MODULE. `frappe_manager.commands.__init__` rebinds the name `create` to the command
    # function, so plain attribute access and `import ... as` both hand back the function.
    create_mod = importlib.import_module("frappe_manager.commands.create")

    service = MagicMock()
    service.get_bench.return_value = bench
    monkeypatch.setattr(create_mod, "BenchService", lambda *_a, **_kw: service)
    monkeypatch.setattr(create_mod, "get_global_output_handler", MagicMock)

    def _run(apps: tuple[str, ...] = ("erpnext",), admin_pass: str | None = None):
        _add_site_to_bench(
            benchname=BENCH,
            site=SECOND,
            services_manager=MagicMock(),
            verbose=False,
            apps=list(apps),
            admin_pass=admin_pass,
        )

    return _run


# --------------------------------------------------------------------------- the order


def test_the_site_is_created_before_its_address_is_published(run, events):
    """Publishing first would take the bench's existing sites down for the duration of a `new-site`
    that may fail, for a site that might never work."""
    run()

    assert events.index(f"new-site:{SECOND}") < events.index("publish")


def test_the_shared_proxy_is_confirmed_after_the_address_is_published(run, bench):
    """`republish_site_map` only proves the bench's OWN nginx re-rendered; the SHARED front
    proxy (`fm_nginx-proxy`) still has to pick up the new container before the site is reachable
    from outside, and that can only be asked for once publishing has actually run."""
    run()

    bench.orchestrator.confirm_proxy_serving.assert_called_once_with()


def test_the_apps_are_installed_before_the_address_is_published(run, events):
    """A site reachable before its apps are in is a site serving errors to real traffic."""
    run()

    assert events.index(f"install-apps:{SECOND}") < events.index("publish")


def test_the_config_is_saved_before_the_compose_is_rendered(run, events):
    """`export_to_compose_inputs` reads the recorded sites, so the record has to be on disk and in
    the object before the render, or the new site's domain is absent from VIRTUAL_HOST."""
    run()

    assert events.index("save-config") < events.index("publish")


# ------------------------------------------------------------------- what it records


def test_the_new_site_is_recorded_alongside_the_existing_one(run, bench):
    """Recorded, not replaced: the bench serves both."""
    run()

    assert set(bench.bench_config.sites) == {FIRST, SECOND}


def test_the_added_site_does_not_become_the_bench_default(run, bench):
    """`bench use` writes a bench-WIDE default, so setting it would move every bare `bench` command
    and every unmatched request onto the new site."""
    run()

    assert bench.site_manager.create_bench_site.call_args.kwargs["set_default"] is False


def test_the_added_site_gets_a_schema_of_its_own(run, bench):
    """Never the bench's `db_name`, which names the first site's schema."""
    run()

    schema = bench.site_manager.create_bench_site.call_args.kwargs["db_name"]
    assert schema.startswith("fm_b_example_com_")


# ------------------------------------------------------ B24: record before the kill window


def test_the_record_is_saved_before_new_site_runs(run, events):
    """A kill or a caught failure after `new-site` must not lose fmx's own record of the site it
    just started. The save that puts `[sites]`/`[site_creation]` on disk happens first."""
    run()

    assert events.index("save-config") < events.index(f"new-site:{SECOND}")


def test_a_site_creation_marker_names_the_site_while_new_site_runs(run, bench):
    """`[site_creation]` is set, and names this site, by the time `new-site` is called."""
    captured = {}

    def _new_site(**kw):
        captured["marker"] = bench.bench_config.site_creation

    bench.site_manager.create_bench_site.side_effect = _new_site

    run()

    assert captured["marker"] is not None
    assert captured["marker"].site == SECOND


def test_the_marker_is_cleared_once_the_site_works(run, bench):
    """Cleared on the success path -- `fmx info` after a clean create must not show the site as
    unfinished."""
    run()

    assert bench.bench_config.site_creation is None



# --------------------------------------------------------------------- the failure path


def test_a_failed_site_leaves_the_bench_alone(run, bench):
    """The cleanup a failed CREATE runs is `remove_bench`. Running it here would destroy a bench full
    of working sites because one addition failed."""
    bench.site_manager.create_bench_site.side_effect = RuntimeError("new-site exploded")

    with pytest.raises(RuntimeError):
        run()

    bench.remove_bench.assert_not_called()


def test_a_failed_site_is_never_published(run, bench, events):
    """Compose is not rewritten and nginx is not touched, so no traffic is ever routed at a site that
    does not work."""
    bench.site_manager.create_bench_site.side_effect = RuntimeError("new-site exploded")

    with pytest.raises(RuntimeError):
        run()

    assert "publish" not in events
    assert "publish" not in events


def test_a_failed_site_stays_recorded_as_unfinished(run, bench):
    """B24: the record is saved to disk BEFORE `new-site` runs, not after the site works, so a
    failure after that point leaves `[sites]` and `[site_creation]` behind -- visible to `fmx
    info`/`fmx list`, with `fmx delete shop/b.example.com` as the one way out -- instead of
    nothing."""
    bench.site_manager.create_bench_site.side_effect = RuntimeError("new-site exploded")

    with pytest.raises(RuntimeError):
        run()

    assert SECOND in bench.bench_config.sites
    assert bench.bench_config.site_creation is not None
    assert bench.bench_config.site_creation.site == SECOND
    bench.save_bench_config.assert_called_once()


def test_a_preflight_refusal_leaves_no_marker_and_no_recorded_site(run, bench):
    """B24: `prepare_site_database`'s external-DB preflight can refuse before `new-site` ever
    runs. The marker (and the save that would put it and `[sites]` on disk) wait until AFTER that
    preflight passes, so a refusal here leaves neither recorded: a plain retry is not blocked by a
    stale `[site_creation]` or a `[sites]` entry for a site that was never actually started."""
    bench.orchestrator.prepare_site_database.side_effect = RuntimeError("preflight refused")

    with pytest.raises(RuntimeError):
        run()

    assert bench.bench_config.site_creation is None
    bench.save_bench_config.assert_not_called()


def test_a_preflight_refusal_warns_without_naming_a_delete(monkeypatch):
    """The generic failure warning names `fmx delete` only when something was actually recorded.
    A preflight refusal recorded nothing, so sending the operator to delete a site that was never
    saved would be a dead end."""
    create_mod = importlib.import_module("frappe_manager.commands.create")

    output = MagicMock()
    refused_bench = MagicMock()
    refused_bench.name = BENCH
    refused_bench.path = MagicMock()
    refused_bench.bench_config.sites = {FIRST: SiteConfig(database=None)}
    refused_bench.bench_config.site_creation = None
    refused_bench.orchestrator.prepare_site_database.side_effect = RuntimeError("preflight refused")

    service = MagicMock()
    service.get_bench.return_value = refused_bench
    monkeypatch.setattr(create_mod, "BenchService", lambda *_a, **_kw: service)
    monkeypatch.setattr(create_mod, "get_global_output_handler", lambda: output)

    with pytest.raises(RuntimeError):
        create_mod._add_site_to_bench(
            benchname=BENCH,
            site=SECOND,
            services_manager=MagicMock(),
            verbose=False,
            apps=[],
        )

    warned = output.warning.call_args.args[0]
    assert "fmx delete" not in warned


def test_a_failed_app_install_also_leaves_the_bench_alone(run, bench, events):
    """The site exists by then, so this is the case where the temptation to "clean up" is strongest
    and would be the most destructive."""
    bench.app_manager.install_apps_to_site.side_effect = RuntimeError("install exploded")

    with pytest.raises(RuntimeError):
        run()

    bench.remove_bench.assert_not_called()
    assert "publish" not in events


def test_a_failed_app_install_still_clears_the_marker(run, bench):
    """B24 follow-up: the site exists and is recorded by the time apps install, so the marker is
    cleared right after `set_bench_site_config` -- BEFORE `install_apps_to_site`, which raises on
    a failed app (unlike `_phase6_install_apps` on the fresh-bench path, which swallows and
    returns False). Clearing only after it would leave `[site_creation]` on disk forever for a
    site that works and serves, refusing a later `fmx create`/`fmx switch` on the bench with no
    way out but `fmx delete`, which would drop a working site."""
    bench.app_manager.install_apps_to_site.side_effect = RuntimeError("install exploded")

    with pytest.raises(RuntimeError):
        run()

    assert bench.bench_config.site_creation is None


# ------------------------------------------------------------------------ the admin password


def test_the_added_site_gets_its_own_minted_admin_password(run, bench):
    """An added site used to fall through to the bench's own `admin_pass`, which is never
    persisted, so every site after the first was created with whatever literal that field
    defaulted to -- every added site's login answered to `admin`. The site now gets a password of
    its own, minted fresh and never equal to the bench-level value."""
    bench.bench_config.admin_pass = "bench-level-literal"

    run()

    created_pass = bench.site_manager.create_bench_site.call_args.kwargs["admin_pass"]
    assert created_pass is not None
    assert created_pass != "bench-level-literal"


def test_the_added_sites_minted_password_is_recorded(run, bench):
    """Previously nothing was recorded for an added site at all. The exact value handed to
    `create_bench_site` must be the one written to the new site's own `site_config.json`, or `fm
    info` would report a password that does not open the site."""
    run()

    created_pass = bench.site_manager.create_bench_site.call_args.kwargs["admin_pass"]
    bench.set_bench_site_config.assert_called_once_with(SECOND, {"admin_password": created_pass})


def test_an_explicit_admin_pass_is_honoured_without_minting(run, bench):
    """`--admin-pass` on `fm create BENCH/SITE` is threaded straight through to the new site;
    minting only fills in when the operator did not supply one."""
    run(admin_pass="operator-chosen-secret")

    assert bench.site_manager.create_bench_site.call_args.kwargs["admin_pass"] == "operator-chosen-secret"
    bench.set_bench_site_config.assert_called_once_with(SECOND, {"admin_password": "operator-chosen-secret"})


def test_a_worker_start_failure_is_reported_and_exits_cleanly(monkeypatch):
    """`get_bench(start_workers_if_stopped=True, ...)` reaching for a stopped bench's containers
    can fail (docker down, compose broken, a port taken); that used to surface as a raw traceback
    instead of the one thing to do about it."""
    create_mod = importlib.import_module("frappe_manager.commands.create")

    output = MagicMock()
    service = MagicMock()
    service.get_bench.side_effect = RuntimeError("compose up failed")
    monkeypatch.setattr(create_mod, "BenchService", lambda *_a, **_kw: service)
    monkeypatch.setattr(create_mod, "get_global_output_handler", lambda: output)

    with pytest.raises(typer.Exit) as exc:
        create_mod._add_site_to_bench(
            benchname=BENCH,
            site=SECOND,
            services_manager=MagicMock(),
            verbose=False,
            apps=[],
        )

    assert exc.value.exit_code == 1
    output.display_error.assert_called_once_with(
        f"Could not start {BENCH}'s workers, so {SECOND} was not created; nothing was changed."
    )
    output.print.assert_called_once_with(f"  Start the bench first: fmx start {BENCH}", emoji_code="")


def test_a_bench_that_cannot_resolve_keeps_its_own_message(monkeypatch):
    """A bench that does not resolve at all is not a stopped-workers problem: it must keep
    `BenchNotFoundError`'s own message and suggestion, not be recast as one."""
    create_mod = importlib.import_module("frappe_manager.commands.create")

    output = MagicMock()
    service = MagicMock()
    service.get_bench.side_effect = BenchNotFoundError(BENCH, MagicMock())
    monkeypatch.setattr(create_mod, "BenchService", lambda *_a, **_kw: service)
    monkeypatch.setattr(create_mod, "get_global_output_handler", lambda: output)

    with pytest.raises(BenchNotFoundError):
        create_mod._add_site_to_bench(
            benchname=BENCH,
            site=SECOND,
            services_manager=MagicMock(),
            verbose=False,
            apps=[],
        )

    output.display_error.assert_not_called()
    output.print.assert_not_called()


def test_a_ctrl_c_mid_create_still_warns_about_the_partial_site(monkeypatch):
    """`KeyboardInterrupt` is a `BaseException`, not an `Exception`; the warning naming the
    partial site directory and schema must still run before it propagates, not be skipped."""
    create_mod = importlib.import_module("frappe_manager.commands.create")

    output = MagicMock()
    interrupted_bench = MagicMock()
    interrupted_bench.name = BENCH
    interrupted_bench.path = MagicMock()
    interrupted_bench.bench_config.sites = {FIRST: SiteConfig(database=None)}
    interrupted_bench.site_manager.create_bench_site.side_effect = KeyboardInterrupt()

    service = MagicMock()
    service.get_bench.return_value = interrupted_bench
    monkeypatch.setattr(create_mod, "BenchService", lambda *_a, **_kw: service)
    monkeypatch.setattr(create_mod, "get_global_output_handler", lambda: output)

    with pytest.raises(KeyboardInterrupt):
        create_mod._add_site_to_bench(
            benchname=BENCH,
            site=SECOND,
            services_manager=MagicMock(),
            verbose=False,
            apps=[],
        )

    output.warning.assert_called_once()
    warned = output.warning.call_args.args[0]
    assert SECOND in warned
    assert "partial site" in warned
    interrupted_bench.remove_bench.assert_not_called()
