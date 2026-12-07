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

from frappe_manager.commands.create import create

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
