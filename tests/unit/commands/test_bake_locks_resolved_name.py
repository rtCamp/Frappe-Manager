"""B125: `fmx bake` must lock the RESOLVED bench name, not the raw argument.

Every other bench-mutating command locks the name its typer argument callback already
resolved (legacy short names included: `fmx restart shop` locks `bench-shop.localhost.lock`
the same as `fmx restart shop.localhost` would). `bake`'s own `benchname` argument carries no
such callback -- `None` has to raise a usage error instead of falling through to
`sitename_callback`'s interactive picker -- so it used to resolve the name deep inside its own
body, AFTER `@bench_lock` had already gripped the raw argument. A bake on the legacy short name
`shop` locked `bench-shop.lock`, leaving `bench-shop.localhost.lock` free for a `restart` to grab
at the same time.
"""

from importlib import import_module

import typer
from typer.testing import CliRunner

from frappe_manager.commands.bake import bake
from frappe_manager.site_manager.modules.bake import BakeManager
from frappe_manager.utils.process_lock import acquire, bench_lock_path

# `frappe_manager.commands` re-exports the `bake` FUNCTION under the same name, shadowing the
# submodule attribute, so the module itself has to come from the import system.
bake_cmd = import_module("frappe_manager.commands.bake")

runner = CliRunner()

_CONFIG = """\
name = "shop.localhost"
developer_mode = true
admin_tools = true
environment = "dev"
runtime = "mount"
image = "local/shop"
"""


def _make_legacy_bench(tmp_path):
    """A bench created before names and sites came apart: directory `shop.localhost`, so
    `fmx bake shop` (the short name) has to resolve through the same legacy fallback
    `sitename_callback` gives every other command."""
    bench_dir = tmp_path / "shop.localhost"
    bench_dir.mkdir(parents=True)
    (bench_dir / "bench_config.toml").write_text(_CONFIG)
    return tmp_path


def cli(monkeypatch, tmp_path):
    monkeypatch.setattr(bake_cmd, "CLI_BENCHES_DIRECTORY", tmp_path)
    monkeypatch.setattr("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", tmp_path)
    app = typer.Typer()
    app.command("bake")(bake)
    return app


def test_bake_on_a_short_name_locks_the_resolved_dot_localhost_name(monkeypatch, tmp_path):
    _make_legacy_bench(tmp_path)
    app = cli(monkeypatch, tmp_path)

    seen = {}

    def fake_bake(self, tag=None, push=None, nginx_tag=None):
        # Runs while bake's own SHARED grip is held -- so the resolved name must refuse a
        # conflicting EXCLUSIVE grip, while the never-locked raw short name must not.
        raw_handle = acquire(bench_lock_path("shop"), exclusive=True)
        resolved_handle = acquire(bench_lock_path("shop.localhost"), exclusive=True)
        seen["raw_name_lockable"] = raw_handle is not None
        seen["resolved_name_lockable"] = resolved_handle is not None
        if raw_handle is not None:
            raw_handle.close()
        if resolved_handle is not None:
            resolved_handle.close()
        return "local/shop:t1"

    monkeypatch.setattr(BakeManager, "bake", fake_bake)

    result = runner.invoke(app, ["shop"])

    assert result.exit_code == 0, result.output
    assert seen["raw_name_lockable"] is True  # bake never touched "shop"'s lock
    assert seen["resolved_name_lockable"] is False  # "shop.localhost" was held, shared, by bake


def test_bake_on_a_short_name_refuses_while_restart_holds_the_resolved_name(monkeypatch, tmp_path):
    _make_legacy_bench(tmp_path)
    app = cli(monkeypatch, tmp_path)

    baked = []
    monkeypatch.setattr(BakeManager, "bake", lambda self, tag=None, push=None, nginx_tag=None: baked.append(1))

    # Simulates a concurrent `fmx restart shop.localhost` already holding the bench exclusively.
    handle = acquire(bench_lock_path("shop.localhost"), exclusive=True, holder="restart")
    try:
        result = runner.invoke(app, ["shop"])
    finally:
        handle.close()

    assert result.exit_code != 0
    assert "shop.localhost is busy: restart" in result.output
    assert baked == []
