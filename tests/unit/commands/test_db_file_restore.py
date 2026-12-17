"""`--db-file` dump restore: the decisions, not the wording.

Covers the shared restore sequence (`restore_site_db_file` and its helpers) plus both CLI
surfaces: `fmx create --db-file`'s refusals and its keep-the-bench failure path, and
`fmx update BENCH/SITE --db-file`'s flag-mix refusal and `--dry-run` no-op.
"""

import gzip
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.create import create
from frappe_manager.commands.update import update
from frappe_manager.site_manager.modules.db_file_restore import (
    DbFileRestoreError,
    _dump_frappe_version,
    _installed_frappe_version,
    _site_has_certificate,
    _cause_line,
    _warn_if_apps_missing,
    _warn_if_dump_newer,
    restore_site_db_file,
    retry_command,
    validate_db_file,
)
from frappe_manager.ssl_manager import SUPPORTED_SSL_TYPES

runner = CliRunner()


def _said(result) -> str:
    """Rich reflows a panel to the terminal width, so a long retry command can wrap across
    lines; this collapses whitespace so a substring match survives the wrap."""
    text = (result.output or "").translate({ord(c): " " for c in "\u2502\u2500\u256d\u256e\u2570\u256f"})
    return " ".join(text.split())


# ------------------------------------------------------------------ validate_db_file


def test_a_plain_sql_file_is_accepted(tmp_path):
    f = tmp_path / "dump.sql"
    f.write_text("-- dump")
    assert validate_db_file(f) == f


def test_a_gzipped_sql_file_is_accepted(tmp_path):
    f = tmp_path / "dump.sql.gz"
    f.write_bytes(gzip.compress(b"-- dump"))
    assert validate_db_file(f) == f


def test_an_unsupported_extension_is_refused(tmp_path):
    f = tmp_path / "dump.tar.gz"
    f.write_text("nope")
    with pytest.raises(ValueError, match="sql"):
        validate_db_file(f)


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(ValueError, match="no such file"):
        validate_db_file(tmp_path / "missing.sql")


# ------------------------------------------------------------------ version-mismatch decision


def test_dump_version_is_read_from_the_app_name_version_pair():
    text = "INSERT INTO `tabInstalled Application` VALUES ('x','frappe','16.0.0','develop',1,1);"
    assert _dump_frappe_version(text) == "16.0.0"


def test_no_frappe_row_yields_no_version():
    assert _dump_frappe_version("INSERT INTO `tabSomethingElse` VALUES (1);") is None


def test_installed_version_is_read_off_the_running_container():
    bench = MagicMock()
    bench.app_manager._container_capture.return_value = SimpleNamespace(combined=["__version__ = '15.44.2'"])
    assert _installed_frappe_version(bench) == "15.44.2"


def test_a_newer_dump_warns():
    output = MagicMock()
    bench = MagicMock()
    bench.app_manager._container_capture.return_value = SimpleNamespace(combined=["__version__ = '15.44.2'"])
    dump = "INSERT INTO `tabInstalled Application` VALUES ('x','frappe','16.0.0','develop',1,1);"
    _warn_if_dump_newer(output, dump, bench)
    assert output.warning.called
    assert "16.0.0" in output.warning.call_args[0][0]


def test_an_older_or_equal_dump_does_not_warn():
    output = MagicMock()
    bench = MagicMock()
    bench.app_manager._container_capture.return_value = SimpleNamespace(combined=["__version__ = '16.0.0'"])
    dump = "INSERT INTO `tabInstalled Application` VALUES ('x','frappe','15.44.2','develop',1,1);"
    _warn_if_dump_newer(output, dump, bench)
    assert not output.warning.called


def test_an_unparseable_version_never_warns():
    output = MagicMock()
    bench = MagicMock()
    bench.app_manager._container_capture.return_value = SimpleNamespace(combined=[])
    _warn_if_dump_newer(output, "no version row here", bench)
    assert not output.warning.called


# ------------------------------------------------------------------ site identity rewrite


def test_a_site_with_no_certificate_gets_http_identity():
    bench = SimpleNamespace(bench_config=SimpleNamespace(ssl_certificates=[]))
    assert _site_has_certificate(bench, "shop.localhost") is False


def test_a_site_with_a_live_certificate_gets_https_identity():
    cert = SimpleNamespace(domain="shop.localhost", ssl_type=SUPPORTED_SSL_TYPES.le)
    bench = SimpleNamespace(bench_config=SimpleNamespace(ssl_certificates=[cert]))
    assert _site_has_certificate(bench, "shop.localhost") is True


def test_a_disabled_certificate_entry_does_not_count():
    cert = SimpleNamespace(domain="shop.localhost", ssl_type=SUPPORTED_SSL_TYPES.none)
    bench = SimpleNamespace(bench_config=SimpleNamespace(ssl_certificates=[cert]))
    assert _site_has_certificate(bench, "shop.localhost") is False


# ------------------------------------------------------------------ restore_site_db_file


def _bench():
    bench = MagicMock()
    bench.name = "shop"
    bench.bench_config.ssl_certificates = []
    bench.app_manager.bench_cli_cmd = ["/opt/bench"]
    bench.app_manager._container_capture.return_value = SimpleNamespace(combined=[])
    return bench


def test_a_missing_encryption_key_warns_and_writes_nothing(tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    bench = _bench()
    output = MagicMock()
    with patch("frappe_manager.site_manager.modules.db_file_restore.DeployOrchestrator"):
        restore_site_db_file(bench, "shop.localhost", db_file, encryption_key=None, output=output)
    assert any("no --encryption-key" in c.args[0] for c in output.warning.call_args_list)
    assert not any(c.args[1].get("encryption_key") for c in bench.set_bench_site_config.call_args_list)


def test_a_given_encryption_key_is_written_before_the_import(tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    bench = _bench()
    orchestrator_cls = MagicMock()
    with patch("frappe_manager.site_manager.modules.db_file_restore.DeployOrchestrator", orchestrator_cls):
        restore_site_db_file(bench, "shop.localhost", db_file, encryption_key="k123", output=MagicMock())
    calls = bench.set_bench_site_config.call_args_list
    key_call_index = next(i for i, c in enumerate(calls) if c.args[1] == {"encryption_key": "k123"})
    restore_call_index = orchestrator_cls.return_value._restore_db.call_args
    assert restore_call_index is not None
    assert key_call_index == 0, "the key must land before _restore_db ever runs"


def test_host_name_is_rewritten_to_the_new_site_not_search_replaced(tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    bench = _bench()
    with patch("frappe_manager.site_manager.modules.db_file_restore.DeployOrchestrator"):
        restore_site_db_file(bench, "shop.localhost", db_file, encryption_key="k", output=MagicMock())
    host_name_calls = [c for c in bench.set_bench_site_config.call_args_list if "host_name" in c.args[1]]
    assert len(host_name_calls) == 1
    assert host_name_calls[0].args == ("shop.localhost", {"host_name": "http://shop.localhost"})


def test_bench_migrate_runs_for_the_restored_site(tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    bench = _bench()
    with patch("frappe_manager.site_manager.modules.db_file_restore.DeployOrchestrator"):
        restore_site_db_file(bench, "shop.localhost", db_file, encryption_key="k", output=MagicMock())
    migrate_cmd = bench.app_manager._container_run.call_args[0][0]
    assert migrate_cmd == "/opt/bench --site shop.localhost migrate"


def test_a_plain_sql_file_is_handed_to_restore_db_unchanged(tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    bench = _bench()
    orchestrator_cls = MagicMock()
    with patch("frappe_manager.site_manager.modules.db_file_restore.DeployOrchestrator", orchestrator_cls):
        restore_site_db_file(bench, "shop.localhost", db_file, encryption_key="k", output=MagicMock())
    _, kwargs = orchestrator_cls.return_value._restore_db.call_args
    args = orchestrator_cls.return_value._restore_db.call_args.args
    assert args[1] == db_file


def test_a_gzipped_file_is_decompressed_and_the_temp_file_is_cleaned_up(tmp_path):
    db_file = tmp_path / "dump.sql.gz"
    db_file.write_bytes(gzip.compress(b"-- dump"))
    bench = _bench()
    orchestrator_cls = MagicMock()
    with patch("frappe_manager.site_manager.modules.db_file_restore.DeployOrchestrator", orchestrator_cls):
        restore_site_db_file(bench, "shop.localhost", db_file, encryption_key="k", output=MagicMock())
    staged_path = orchestrator_cls.return_value._restore_db.call_args.args[1]
    assert staged_path != db_file
    assert not staged_path.exists(), "the decompressed temp file must not outlive the restore"


def test_confirmed_true_is_the_create_default_and_flows_to_restore_db(tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    bench = _bench()
    orchestrator_cls = MagicMock()
    with patch("frappe_manager.site_manager.modules.db_file_restore.DeployOrchestrator", orchestrator_cls):
        restore_site_db_file(bench, "shop.localhost", db_file, encryption_key="k", output=MagicMock())
    assert orchestrator_cls.return_value._restore_db.call_args.kwargs["confirmed"] is True


def test_update_can_pass_confirmed_false_through(tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    bench = _bench()
    orchestrator_cls = MagicMock()
    with patch("frappe_manager.site_manager.modules.db_file_restore.DeployOrchestrator", orchestrator_cls):
        restore_site_db_file(bench, "shop.localhost", db_file, encryption_key="k", output=MagicMock(), confirmed=False)
    assert orchestrator_cls.return_value._restore_db.call_args.kwargs["confirmed"] is False


def test_an_import_failure_raises_a_restore_error_and_still_cleans_up_the_temp_file(tmp_path):
    db_file = tmp_path / "dump.sql.gz"
    db_file.write_bytes(gzip.compress(b"-- dump"))
    bench = _bench()
    orchestrator_cls = MagicMock()
    orchestrator_cls.return_value._restore_db.side_effect = RuntimeError("mariadb exploded")
    with patch("frappe_manager.site_manager.modules.db_file_restore.DeployOrchestrator", orchestrator_cls), pytest.raises(DbFileRestoreError):
        restore_site_db_file(bench, "shop.localhost", db_file, encryption_key="k", output=MagicMock())
    staged_path = orchestrator_cls.return_value._restore_db.call_args.args[1]
    assert not staged_path.exists()


def test_retry_command_names_the_exact_update_invocation(tmp_path):
    db_file = tmp_path / "dump.sql"
    assert retry_command("shop", "shop.localhost", db_file) == f"fmx update shop/shop.localhost --db-file {db_file}"


# ------------------------------------------------------------------ fmx create --db-file


@pytest.fixture
def create_cli():
    test_app = typer.Typer()
    test_app.command("create")(create)
    return test_app


def _invoke_create(cli, args):
    with patch("frappe_manager.commands.create.BenchService") as bench_service_cls:
        result = runner.invoke(
            cli,
            args,
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
            env={"COLUMNS": "200"},
        )
    return result, bench_service_cls


@pytest.fixture
def benches(tmp_path):
    root = tmp_path / "sites"
    root.mkdir(parents=True)
    with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", root):
        yield root


def test_bench_only_refuses_db_file(create_cli, benches):
    result, bench_service_cls = _invoke_create(create_cli, ["fresh", "--bench-only", "--db-file", "x.sql"])
    assert result.exit_code == 2
    assert bench_service_cls.called is False


def test_an_added_site_refuses_db_file_and_points_at_update(create_cli, benches):
    (benches / "existing.localhost").mkdir()
    result, bench_service_cls = _invoke_create(
        create_cli, ["existing.localhost/new.example.com", "--db-file", "x.sql"]
    )
    assert result.exit_code == 2
    assert "fmx update" in _said(result)
    assert bench_service_cls.called is False


def test_attach_existing_site_and_db_file_are_refused_together(create_cli, benches):
    result, bench_service_cls = _invoke_create(
        create_cli,
        ["fresh", "--db-host", "h", "--db-name", "n", "--db-password", "p", "--attach-existing-site", "--db-file", "x.sql"],
    )
    assert result.exit_code == 2
    assert bench_service_cls.called is False


def test_a_missing_db_file_is_refused_before_anything_is_created(create_cli, benches, tmp_path):
    result, bench_service_cls = _invoke_create(create_cli, ["fresh", "--db-file", str(tmp_path / "nope.sql")])
    assert result.exit_code == 2
    assert bench_service_cls.called is False


def test_a_restore_failure_keeps_the_bench_and_names_the_retry_command(create_cli, benches, tmp_path):
    """The bench and its empty site were already created successfully; only the dump failed, so
    `create_bench` is still called and nothing removes what it built."""
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    with patch("frappe_manager.commands.create.restore_site_db_file", side_effect=RuntimeError("boom")):
        result, bench_service_cls = _invoke_create(create_cli, ["fresh", "--db-file", str(db_file)])
    assert result.exit_code == 1
    assert bench_service_cls.return_value.create_bench.called is True
    assert f"fmx update fresh/fresh.localhost --db-file {db_file}" in _said(result)


def test_a_successful_restore_calls_the_shared_helper_with_the_sites_name(create_cli, benches, tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    with patch("frappe_manager.commands.create.restore_site_db_file") as restore:
        result, bench_service_cls = _invoke_create(create_cli, ["fresh", "--db-file", str(db_file), "--encryption-key", "k9"])
    assert result.exit_code == 0
    assert restore.call_args.kwargs["encryption_key"] == "k9"
    assert restore.call_args.args[1] == "fresh.localhost"


# ------------------------------------------------------------------ fmx update --db-file


@pytest.fixture
def update_cli():
    test_app = typer.Typer()
    test_app.command("update")(update)
    return test_app


def _benches(tmp_path):
    """A benches directory holding just `shop`, for the address callback to resolve against."""
    benches = tmp_path / "benches"
    (benches / "shop").mkdir(parents=True, exist_ok=True)
    return benches


def _invoke_update(cli, args, bench=None, benches_dir=None):
    """Invoke `fmx update` with the address callback pointed at a throwaway benches directory.

    The callback resolves the bench from DISK before the command body runs, so without this the
    tests pass on a developer machine that happens to have a bench of that name and fail on a
    clean runner with BenchNotFoundError. Measured: green locally, six red on CI.
    """
    bench = bench or MagicMock(name="shop")
    bench.site_name = "shop.localhost"
    bench_cls = MagicMock()
    bench_cls.get_object.return_value = bench
    with (
        patch("frappe_manager.commands.update.Bench", bench_cls),
        patch("frappe_manager.commands.update.check_bench_migration_required"),
        patch("frappe_manager.commands.update.restore_site_db_file") as restore,
        patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches_dir),
    ):
        result = runner.invoke(cli, args, obj={"services": MagicMock(), "site": None}, env={"COLUMNS": "200"})
    return result, restore, bench


def test_db_file_mixed_with_another_flag_is_refused(update_cli, tmp_path):
    result, restore, _ = _invoke_update(update_cli, ["shop", "--db-file", "x.sql", "--environment", "prod"], benches_dir=_benches(tmp_path))
    assert result.exit_code == 2
    assert restore.called is False


def test_dry_run_prints_the_plan_and_never_calls_restore(update_cli, tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    result, restore, _ = _invoke_update(update_cli, ["shop", "--db-file", str(db_file), "--dry-run"], benches_dir=_benches(tmp_path))
    assert result.exit_code == 0
    assert restore.called is False
    assert "Would load" in _said(result)


def test_a_site_less_address_defaults_to_the_benchs_primary_site(update_cli, tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    result, restore, bench = _invoke_update(update_cli, ["shop", "--db-file", str(db_file), "--yes"], benches_dir=_benches(tmp_path))
    assert result.exit_code == 0
    assert restore.call_args.args[1] == "shop.localhost"


def test_yes_is_threaded_through_as_the_confirmed_flag(update_cli, tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    result, restore, _ = _invoke_update(update_cli, ["shop", "--db-file", str(db_file), "--yes"], benches_dir=_benches(tmp_path))
    assert result.exit_code == 0
    assert restore.call_args.kwargs["confirmed"] is True


def test_missing_yes_is_also_threaded_through_as_confirmed_false(update_cli, tmp_path):
    db_file = tmp_path / "dump.sql"
    db_file.write_text("-- dump")
    result, restore, _ = _invoke_update(update_cli, ["shop", "--db-file", str(db_file)], benches_dir=_benches(tmp_path))
    assert result.exit_code == 0
    assert restore.call_args.kwargs["confirmed"] is False


def test_an_unsupported_extension_is_refused_before_any_call(update_cli, tmp_path):
    db_file = tmp_path / "dump.tar"
    db_file.write_text("nope")
    result, restore, _ = _invoke_update(update_cli, ["shop", "--db-file", str(db_file)], benches_dir=_benches(tmp_path))
    assert result.exit_code == 2
    assert restore.called is False


class TestMissingAppsWarning:
    """A dump whose site had apps this bench lacks must be caught BEFORE the restore runs.

    Measured on a real restore: an erpnext dump into a frappe-only bench loaded fine and then
    died inside `bench migrate` with `ModuleNotFoundError: No module named 'erpnext'` under
    forty lines of importlib frames.
    """

    @staticmethod
    def _bench(app_names):
        """A bench whose config exposes ONLY the attribute the real BenchConfig has.

        Deliberately not a MagicMock: one answers every attribute, which is how a first version
        of this check reached a live host reading `bench_config.apps` -- a field that does not
        exist -- and raised "'BenchConfig' object has no attribute 'apps'" instead of warning.
        """
        apps = [SimpleNamespace(name=name) for name in app_names]
        return SimpleNamespace(name="mybench", bench_config=SimpleNamespace(apps_list=apps))

    def test_the_field_this_check_reads_is_the_one_benchconfig_actually_has(self):
        from frappe_manager.site_manager.bench_config import BenchConfig

        assert "apps_list" in BenchConfig.model_fields
        assert "apps" not in BenchConfig.model_fields

    def test_an_app_the_bench_lacks_is_named_with_the_command_that_adds_it(self, tmp_path):
        output = MagicMock()
        dump = "INSERT INTO `tabInstalled Application` VALUES (1,'frappe','16.0.1','x'),(2,'erpnext','16.0.2','y');"
        _warn_if_apps_missing(output, dump, self._bench([]), "s.localhost", tmp_path / "d.sql")

        message = output.warning.call_args[0][0]
        assert "erpnext" in message
        assert "fmx apps add mybench erpnext" in message

    def test_nothing_is_said_when_the_bench_already_has_every_app(self, tmp_path):
        output = MagicMock()
        dump = "INSERT INTO `tabInstalled Application` VALUES (1,'frappe','16.0.1','x'),(2,'erpnext','16.0.2','y');"
        _warn_if_apps_missing(output, dump, self._bench(["erpnext"]), "s.localhost", tmp_path / "d.sql")

        output.warning.assert_not_called()


class TestCauseLine:
    def test_a_container_traceback_is_reported_as_its_last_line(self):
        """bench migrate fails with a Python traceback and the DockerException carries all of
        it; the operator gets the one line that says what broke."""
        error = Exception("boom")
        error.output = SimpleNamespace(
            combined=[
                "Traceback (most recent call last):",
                '  File "frappe/__init__.py", line 858, in get_module',
                "ModuleNotFoundError: No module named 'erpnext'",
            ]
        )
        assert _cause_line(error) == "ModuleNotFoundError: No module named 'erpnext'"

    def test_an_error_carrying_no_output_still_says_something(self):
        assert _cause_line(ValueError("plain failure")) == "plain failure"


class TestDbFileAndDbSiteAreExclusive:
    """--db-file and --db-site both load data into the new site, and `fmx create` is the one
    command that offers both. Given together they used to be ACCEPTED: the create started
    building, and whichever source ran last would have decided the site's data silently."""

    def test_giving_both_is_refused_before_any_bench_work(self, create_cli, benches, tmp_path):
        db_file = tmp_path / "dump.sql"
        db_file.write_text("-- dump")
        result, bench_service_cls = _invoke_create(
            create_cli, ["ztmp", "--db-file", str(db_file), "--db-site", "other/site.localhost"]
        )
        assert result.exit_code == 2
        assert bench_service_cls.called is False
