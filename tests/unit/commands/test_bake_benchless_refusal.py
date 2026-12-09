"""`fm bake` with no bench name and no `--apps`/`--config` is a usage error.

`bake` has two modes, and the benchname help says so: with a bench it bakes that bench's apps,
without one it needs `--apps` or a `--config` to know what to build. The third shape -- nothing at
all -- used to fall through to the bench branch and hand `None` to `sitename_callback`, whose
interactive picker would then offer to bake whatever bench it landed on. That is the same trap
`arguments.py` documents `RequiredBenchNameArgument` as existing to prevent for `fm prune` and
`fm switch`: a destructive-ish command silently choosing its own target.

So the refusal is the contract: nonzero exit, the standalone-bake usage message, and
`sitename_callback` never reached.
"""

from importlib import import_module
from unittest import mock
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager import CLI_BENCH_CONFIG_FILE_NAME
from frappe_manager.commands.bake import bake
from frappe_manager.site_manager.bench_config import BenchConfig, BenchRuntime, Deployment, Deployments
from frappe_manager.site_manager.modules.bake import BakeManager

# `frappe_manager.commands` re-exports the `bake` FUNCTION under the same name, shadowing the
# submodule attribute, so the module itself has to come from the import system.
bake_cmd = import_module("frappe_manager.commands.bake")

runner = CliRunner()


@pytest.fixture
def cli():
    test_app = typer.Typer()
    test_app.command("bake")(bake)
    return test_app


@pytest.fixture
def wired(monkeypatch):
    """Nothing here may reach a bench picker, a bench directory or a build."""
    picker = MagicMock(name="sitename_callback", return_value="picked.localhost")
    baked = MagicMock(name="bake", return_value="ghcr.io/acme/mysite:v1")
    monkeypatch.setattr(bake_cmd, "sitename_callback", picker)
    monkeypatch.setattr(BakeManager, "bake", baked)
    monkeypatch.setattr("frappe_manager.site_manager.modules.bake.DockerClient", MagicMock())
    return picker, baked


def test_no_bench_and_no_apps_or_config_is_refused_instead_of_prompting(cli, wired):
    picker, baked = wired

    result = runner.invoke(cli, [])

    assert result.exit_code != 0
    assert "Standalone bake needs apps" in result.output
    picker.assert_not_called()
    baked.assert_not_called()


def test_the_refusal_survives_options_that_do_not_name_what_to_build(cli, wired):
    """`--image` says where the result goes, not what goes in it, so it is not a standalone spec."""
    picker, baked = wired

    result = runner.invoke(cli, ["--app-image", "ghcr.io/acme/mysite:v1", "--push"])

    assert result.exit_code != 0
    assert "Standalone bake needs apps" in result.output
    picker.assert_not_called()
    baked.assert_not_called()


def test_a_bench_name_still_resolves_through_the_callback(cli, wired):
    """The guard is scoped to the bench-less shape: a named bench must still be validated."""
    picker, _ = wired

    with patch.object(bake_cmd, "apply_config_overlays"):
        runner.invoke(cli, ["some.localhost"])

    picker.assert_called_once_with(mock.ANY, "some.localhost")


def test_apps_alone_still_bakes_without_a_bench(cli, wired):
    """The other half of the guard: --apps IS a standalone spec and must not be refused."""
    _, baked = wired

    result = runner.invoke(cli, ["--apps", "frappe:version-15", "--app-image", "ghcr.io/acme/mysite:v1"])

    assert result.exit_code == 0, result.output
    baked.assert_called_once()


def test_image_runtime_bench_mode_bake_is_refused_before_any_overlay(cli, wired, monkeypatch, tmp_path):
    """An image-runtime bench mounts no editable workspace and keeps its apps inside the image, so
    there is nothing on disk to bake FROM. A bench-mode bake must refuse it with guidance toward
    the standalone bake + `fm switch` flow, and refuse BEFORE persisting a `--config` overlay --
    the old code fell through to `_derive_apps_list` and died on a missing `apps/` path instead."""
    picker, baked = wired  # picker -> "picked.localhost"
    monkeypatch.setattr(bake_cmd, "CLI_BENCHES_DIRECTORY", tmp_path)
    bench_dir = tmp_path / "picked.localhost"
    bench_dir.mkdir()
    (bench_dir / CLI_BENCH_CONFIG_FILE_NAME).write_text("")  # the existence check must pass

    image_cfg = BenchConfig.model_construct(
        runtime=BenchRuntime.image,
        image="local/mydep",
        deployments=Deployments(current=Deployment(app_image="local/mydep:v2", deployed_at="t0", migrate_status="migrated")),
    )
    monkeypatch.setattr(BenchConfig, "import_from_toml", classmethod(lambda cls, path: image_cfg))
    overlay = MagicMock(name="apply_config_overlays")
    monkeypatch.setattr(bake_cmd, "apply_config_overlays", overlay)

    result = runner.invoke(cli, ["picked.localhost", "--config", "x = 1"])

    # Flatten rich's line wrapping so multi-word phrases are matchable.
    flat = " ".join(result.output.split())
    assert result.exit_code != 0
    assert "image-runtime bench" in flat
    assert "fmx switch picked.localhost" in flat  # the supported way forward, naming the bench
    overlay.assert_not_called()  # refused before anything is persisted to disk
    baked.assert_not_called()  # and before the build
