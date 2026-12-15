"""`fm create --dry-run` answers what the flag surface cannot: what will this bench BE?

`fm create` composes its config in three layers -- create defaults, then each `--config` in order,
then the explicit flags (`_build_bench_config`). The result was only observable by creating the
bench and reading `bench_config.toml` afterwards, which is a poor way to find out that a `--config`
key you meant to apply was overridden by a flag default.

This is a preview, not a plan/apply split: `fm create` does not need one. It cannot leave a
half-built bench (`--remove-on-failure`, plus a removal prompt, plus every refusal raised before
the bench directory exists), so there is no partially-applied state for a plan to prevent.

Rendered through `export_to_toml` -- the same writer create uses -- so the preview cannot disagree
with what lands on disk, and every field fm refuses to persist is absent here for free.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager import STABLE_APP_BRANCH_MAPPING_LIST
from frappe_manager.commands.create import create
from frappe_manager.site_manager.bench_config import AppBatchValidationResult, AppValidationResult

runner = CliRunner()


@pytest.fixture
def benches(tmp_path):
    root = tmp_path / "sites"
    root.mkdir(parents=True)
    with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", root):
        yield root


@pytest.fixture
def cli():
    test_app = typer.Typer()
    test_app.command("create")(create)
    return test_app


def _invoke(cli, args):
    with patch("frappe_manager.commands.create.BenchService") as bench_service_cls:
        result = runner.invoke(
            cli,
            [*args, "--dry-run"],
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )
    return result, bench_service_cls


def _fake_validate_ok(apps, token=None, max_workers=10):
    """Stand-in for `AppConfig.validate_repos_batch`: marks every app valid and resolves
    `repo_url`/`default_branch_hint` the same way the real network validator would (B158), so the
    `--apps`/`--config` dry-run tests below exercise the preview without touching the network."""
    results = []
    for app in apps:
        app.repo_url = f"https://github.com/{app.repo}.git"
        if not app.ref:
            app.default_branch_hint = "develop"
        results.append(
            AppValidationResult(
                app_name=app.name,
                repo=app.repo,
                ref=app.ref,
                success=True,
                auth_method="HTTPS",
                validated_url=app.repo_url,
            )
        )
    return AppBatchValidationResult(results=results)


def _invoke_with_apps(cli, args):
    with (
        patch("frappe_manager.commands.create.BenchService"),
        patch(
            "frappe_manager.site_manager.bench_config.AppConfig.validate_repos_batch",
            classmethod(lambda cls, apps, token=None, max_workers=10: _fake_validate_ok(apps)),
        ),
    ):
        return runner.invoke(
            cli,
            [*args, "--dry-run"],
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )


@pytest.mark.timeout(20)
def test_it_creates_nothing(cli, benches):
    result, bench_service_cls = _invoke(cli, ["new.localhost"])

    assert result.exit_code == 0, result.output
    assert bench_service_cls.return_value.create_bench.called is False
    assert not (benches / "new.localhost").exists()


@pytest.mark.timeout(20)
def test_it_prints_the_resolved_config(cli, benches):
    result, _ = _invoke(cli, ["new.localhost"])

    assert 'name = "new.localhost"' in result.output
    assert "runtime =" in result.output


@pytest.mark.timeout(20)
def test_an_explicit_flag_beats_a_config_key(cli, benches):
    """The layering that is otherwise invisible: flags win over `--config`, and the config keys a
    flag does NOT cover must survive."""
    result, _ = _invoke(
        cli,
        ["new.localhost", "--config", 'environment="prod"', "--config", 'upload_limit="1G"', "-e", "dev"],
    )

    assert 'environment = "dev"' in result.output
    assert 'upload_limit = "1G"' in result.output


@pytest.mark.timeout(20)
def test_a_config_key_with_no_colliding_flag_survives_unmodified(cli, benches):
    """B15: `--config` sets a key no flag also touches (`environment`), and a DIFFERENT flag
    (`--python`) sets a key `--config` never mentioned. Neither must be able to blank the other --
    the collision test above only proves a flag beats a `--config` key for the SAME name."""
    result, _ = _invoke(
        cli,
        ["new.localhost", "--config", 'environment = "prod"', "--python", "3.11"],
    )

    assert result.exit_code == 0, result.output
    assert 'environment = "prod"' in result.output
    assert 'python_version = "3.11"' in result.output
    assert not (benches / "new.localhost").exists()


@pytest.mark.timeout(20)
def test_the_github_token_is_absent_entirely(cli, benches):
    """It is no longer written to disk, so the preview of what WOULD be written must not carry it
    at all -- not even as a placeholder. It used to be persisted and previewed as `<redacted>`."""
    result, _ = _invoke(cli, ["new.localhost", "--github-token", "ghp_SUPERSECRET"])

    assert "ghp_SUPERSECRET" not in result.output
    assert "github_token" not in result.output


@pytest.mark.timeout(20)
def test_the_site_creation_marker_is_absent_entirely(cli, benches):
    """B24: `[site_creation]` is a transient marker a successful create clears before it ever
    finishes, so a dry-run preview showing it would promise a key the real write never leaves
    behind. It is set AFTER this check returns, not before."""
    result, _ = _invoke(cli, ["new.localhost"])

    assert "site_creation" not in result.output


@pytest.mark.timeout(20)
def test_provisioning_credentials_are_absent_entirely(cli, benches):
    """`NOT_WRITTEN_TO_DISK` covers the admin credentials and the generated DB password, and the
    preview inherits that from the real writer rather than re-listing them."""
    result, _ = _invoke(cli, ["new.localhost", "--admin-pass", "hunter2"])

    assert "hunter2" not in result.output
    assert "admin_pass" not in result.output


def _json_result(output_text: str) -> dict:
    """The one JSON document on stdout, after whatever prose the command also printed."""
    start = output_text.index("{")
    return json.JSONDecoder().raw_decode(output_text[start:])[0]["result"]


@pytest.mark.timeout(20)
def test_json_dry_run_reflects_the_flag_that_overrode_the_file(cli, benches):
    """`--dry-run --json` must carry the SAME resolved value `--dry-run` alone prints as TOML: a
    flag beating a `--config` key, and nothing recomputed separately."""
    result, _ = _invoke(
        cli,
        ["new.localhost", "--config", 'environment="prod"', "-e", "dev", "--json"],
    )

    assert result.exit_code == 0, result.output
    payload = _json_result(result.output)
    # "config", not "plan": create builds nothing that exists yet, so there is no before-and-after
    # to list, and a reader branches on this rather than on knowing which command it called.
    assert payload["kind"] == "config"
    assert payload["config"]["environment"] == "dev"


@pytest.mark.timeout(20)
def test_an_app_fmx_knows_is_pinned_to_the_branch_frappe_is_on(cli, benches):
    """Unpinned, git hands back the repo's default branch -- `develop` for frappe's own repos --
    against a frappe on version-16. Measured: that combination cloned, built and installed for
    thirteen minutes before dying inside ERPNext on a method signature only develop has, and the
    failure said nothing about branches."""
    result = _invoke_with_apps(cli, ["new.localhost", "--apps", "erpnext"])

    assert result.exit_code == 0, result.output
    assert "[[apps]]" in result.output
    assert 'name = "erpnext"' in result.output
    assert 'repo = "frappe/erpnext"' in result.output
    assert 'ref = "version-16"' in result.output
    assert 'repo_url = "https://github.com/frappe/erpnext.git"' in result.output


@pytest.mark.timeout(20)
def test_frappe_itself_appears_as_a_real_create_would_write_it(cli, benches):
    """No --apps/--config at all: `_ensure_frappe_first` injects frappe pinned to the stable
    branch, and nothing is validated (there is no user-given app to check), so it carries no
    `repo_url` -- only what a real create resolves before ever touching the network."""
    result, _ = _invoke(cli, ["new.localhost"])

    assert result.exit_code == 0, result.output
    apps_section = result.output[result.output.index("[[apps]]") :]
    assert 'name = "frappe"' in apps_section
    assert 'repo = "frappe/frappe"' in apps_section
    assert f'ref = "{STABLE_APP_BRANCH_MAPPING_LIST["frappe"]}"' in apps_section
    assert "repo_url" not in apps_section


@pytest.mark.timeout(20)
def test_apps_from_a_config_file_appear(cli, benches):
    result = _invoke_with_apps(
        cli,
        [
            "new.localhost",
            "--config",
            '[[apps]]\nname = "erpnext"\nrepo = "frappe/erpnext"\nref = "version-14"\n',
        ],
    )

    assert result.exit_code == 0, result.output
    assert 'name = "erpnext"' in result.output
    assert 'repo = "frappe/erpnext"' in result.output
    assert 'ref = "version-14"' in result.output


@pytest.mark.timeout(20)
def test_a_config_apps_entry_overridden_by_the_apps_flag_shows_the_flags_value(cli, benches):
    """`--apps` replaces the whole config-supplied array (frappe first, B15's layering rule
    applied to apps): the preview must show what the FLAG resolved to, never the config's."""
    result = _invoke_with_apps(
        cli,
        [
            "new.localhost",
            "--config",
            '[[apps]]\nname = "erpnext"\nrepo = "frappe/erpnext"\nref = "version-14"\n',
            "--apps",
            "erpnext:version-16",
        ],
    )

    assert result.exit_code == 0, result.output
    assert 'ref = "version-16"' in result.output
    assert "version-14" not in result.output


@pytest.mark.timeout(20)
def test_a_monorepo_app_shows_its_subdirectory(cli, benches):
    result = _invoke_with_apps(cli, ["new.localhost", "--apps", "frappe/frappe:version-15#apps/frappe"])

    assert result.exit_code == 0, result.output
    assert 'subdir_path = "apps/frappe"' in result.output


@pytest.mark.timeout(20)
def test_json_dry_run_carries_the_same_apps_the_toml_preview_shows(cli, benches):
    """`--dry-run --json` is parsed off the identical rendered TOML (`_resolved_config_data`), so
    it must carry the apps array too, not just the scalar keys the earlier json test pins."""
    result = _invoke_with_apps(cli, ["new.localhost", "--apps", "erpnext", "--json"])

    assert result.exit_code == 0, result.output
    payload = _json_result(result.output)
    apps = {app["name"]: app for app in payload["config"]["apps"]}
    assert apps["erpnext"]["ref"] == STABLE_APP_BRANCH_MAPPING_LIST["erpnext"]
    assert apps["frappe"]["ref"] == STABLE_APP_BRANCH_MAPPING_LIST["frappe"]


def test_a_site_added_to_an_existing_bench_is_previewed_not_created(cli, benches, capsys):
    """The only `if dry_run:` used to sit past this branch's own `return`, so `--dry-run` on an
    existing bench performed the REAL add -- starting the bench's workers and reconciling the
    shared database services before dying on a ServicesManager that --dry-run had deliberately
    left unwired ('no attribute database_manager')."""
    bench_dir = benches / "mybench"
    bench_dir.mkdir()
    config = bench_dir / "bench_config.toml"
    config.write_text(
        'name = "mybench"\ndeveloper_mode = true\nenvironment = "dev"\n'
        'frappe_branch = "version-15"\nadmin_pass = "admin"\nname_servers = []\n'
    )
    before = config.read_text()

    with (
        patch("frappe_manager.commands.create.CLI_BENCHES_DIRECTORY", benches),
        patch("frappe_manager.commands.create._add_site_to_bench") as add_site,
        patch("frappe_manager.commands.create.BenchService") as bench_service_cls,
    ):
        result = runner.invoke(
            cli,
            ["mybench/zeel", "--dry-run"],
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock(), "site": "zeel"},
        )

    assert result.exit_code == 0, result.output
    add_site.assert_not_called()
    bench_service_cls.assert_not_called()
    assert config.read_text() == before, "a dry run must not write the bench's config"
    assert "zeel" in result.output
