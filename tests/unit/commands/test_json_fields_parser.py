"""The one `--fields` parser every `--json` command shares: `_apply_fields`
(frappe_manager/commands/arguments.py) feeds the list it parses to `OutputHandler.result_fields`,
and `select_fields` (frappe_manager/output_manager/envelope.py) is the one place that list ever
trims a result before it reaches the envelope.

Contrary to a first guess, an unknown key is IGNORED, not refused -- `select_fields`'s own
docstring says so ("a caller asking for a key this version does not emit wants the rest of its
answer, not an error"), and nothing anywhere raises on one. These tests pin the real behaviour.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.apps.list import list_apps
from frappe_manager.commands.arguments import _apply_fields
from frappe_manager.commands.deploy import switch
from frappe_manager.output_manager import get_global_output_handler, set_global_output_handler
from frappe_manager.output_manager.envelope import select_fields
from frappe_manager.output_manager.rich_output import RichOutputHandler
from frappe_manager.site_manager.bench_config import BenchRuntime

pytestmark = pytest.mark.timeout(15)


class TestSelectFieldsPure:
    """`select_fields(result, fields)`: the trim itself, with no output handler involved."""

    def test_a_known_field_is_kept_alone(self):
        assert select_fields({"name": "a", "status": "running"}, ["name"]) == {"name": "a"}

    def test_every_requested_field_present_is_kept(self):
        row = {"name": "a", "status": "running", "image": "x:1"}
        assert select_fields(row, ["name", "image"]) == {"name": "a", "image": "x:1"}

    def test_a_list_of_records_is_trimmed_row_by_row(self):
        rows = [{"name": "a", "status": "running"}, {"name": "b", "status": "stopped"}]
        assert select_fields(rows, ["name"]) == [{"name": "a"}, {"name": "b"}]

    def test_an_unknown_key_is_dropped_silently_not_refused(self):
        """No exception, no error marker in the result: the rest of the record still answers."""
        result = select_fields({"name": "a", "status": "running"}, ["name", "does-not-exist"])
        assert result == {"name": "a"}

    def test_asking_only_for_unknown_keys_returns_an_empty_record_not_the_whole_thing(self):
        assert select_fields({"name": "a"}, ["nope"]) == {}

    def test_a_dotted_name_is_matched_as_one_literal_key_not_a_nested_path(self):
        """There is no path-walking: a key is kept only if it is LITERALLY present, dot and
        all. Asking for `service.state` never reaches into `{"service": {"state": ...}}`."""
        row = {"service": {"state": "running"}, "name": "a"}
        assert select_fields(row, ["service.state"]) == {}
        # The literal (unusual) key does match, proving the comparison is a plain string equality.
        row_with_literal_dotted_key = {"service.state": "running", "name": "a"}
        assert select_fields(row_with_literal_dotted_key, ["service.state"]) == {"service.state": "running"}

    def test_no_fields_requested_returns_the_whole_result_unchanged(self):
        row = {"name": "a", "status": "running"}
        assert select_fields(row, None) is row
        assert select_fields(row, []) is row

    def test_a_non_dict_non_list_result_passes_through_untouched(self):
        assert select_fields("plain text", ["name"]) == "plain text"
        assert select_fields(None, ["name"]) is None

    def test_a_non_dict_row_inside_a_list_passes_through_untouched(self):
        """A mixed list (e.g. a scalar sentinel beside real records) is trimmed per-row; a row
        that is not itself a dict cannot be keyed into and is left alone."""
        assert select_fields(["x", {"name": "a", "status": "running"}], ["name"]) == ["x", {"name": "a"}]


class TestApplyFieldsParsing:
    """`_apply_fields`: the comma-separated CLI string -> the list `set_result_fields` stores.

    `_apply_fields` imports `get_global_output_handler` lazily (inside the function body), so the
    seam to patch is where it is actually looked up -- `frappe_manager.output_manager` -- not the
    `arguments` module, which never binds that name at all.
    """

    def test_a_comma_separated_string_becomes_a_list_of_trimmed_names(self):
        handler = MagicMock()
        with patch("frappe_manager.output_manager.get_global_output_handler", return_value=handler):
            _apply_fields("name, status ,image")
        handler.set_result_fields.assert_called_once_with(["name", "status", "image"])

    def test_doubled_commas_and_blank_segments_are_dropped(self):
        handler = MagicMock()
        with patch("frappe_manager.output_manager.get_global_output_handler", return_value=handler):
            _apply_fields("name,,status, ,")
        handler.set_result_fields.assert_called_once_with(["name", "status"])

    def test_a_single_field_with_no_comma_is_still_a_one_item_list(self):
        handler = MagicMock()
        with patch("frappe_manager.output_manager.get_global_output_handler", return_value=handler):
            _apply_fields("name")
        handler.set_result_fields.assert_called_once_with(["name"])

    def test_none_clears_any_filter(self):
        handler = MagicMock()
        with patch("frappe_manager.output_manager.get_global_output_handler", return_value=handler):
            _apply_fields(None)
        handler.set_result_fields.assert_called_once_with(None)

    def test_an_all_blank_string_is_parsed_to_an_empty_list_which_the_handler_treats_as_no_filter(self):
        """`_apply_fields` itself hands over `[]`, not `None`, for an all-comma string -- it is
        `OutputHandler.set_result_fields` (`fields or None`) that folds an empty list back to no
        filter, so the end state matches a bare `--fields` omitted entirely."""
        handler = MagicMock()
        with patch("frappe_manager.output_manager.get_global_output_handler", return_value=handler):
            _apply_fields("  ,  ,")
        handler.set_result_fields.assert_called_once_with([])

        real_handler = RichOutputHandler()
        real_handler.set_result_fields([])
        assert real_handler.result_fields is None


# =============================================== applied identically across commands


BENCH = "mybench.localhost"


@pytest.fixture
def real_handler():
    """A real `RichOutputHandler`, not a `MagicMock`: only a real handler actually calls
    `select_fields` inside `print_data`, so this is the one fixture that can prove two commands
    trim their JSON result THE SAME WAY instead of merely both calling `print_data` with
    whatever payload they built."""
    handler = RichOutputHandler()
    set_global_output_handler(handler)
    return handler


def _apps_list_world():
    bench = MagicMock(name="Bench")
    bench.name = BENCH
    bench.bench_config.apps_list = []
    bench_cls = MagicMock()
    bench_cls.get_object.return_value = bench
    ctx = SimpleNamespace(obj={"services": MagicMock(), "verbose": False})
    return bench, bench_cls, ctx


class TestSharedAcrossCommands:
    """`apps list` and `switch` share nothing but `_apply_fields`/`select_fields` -- one builds a
    dict of recorded/installed apps, the other `_switch_result`'s services/image facts -- so a
    `--fields` value that keeps just `bench`/`services` respectively on both is proof of ONE
    parser, not two commands that merely look similar."""

    def test_apps_list_trims_to_the_requested_field(self, real_handler, capsys):
        bench, bench_cls, ctx = _apps_list_world()
        with (
            patch("frappe_manager.commands.apps.list.Bench", bench_cls),
            patch("frappe_manager.commands.apps.list.check_bench_migration_required", MagicMock()),
            patch("frappe_manager.commands.apps.list.host_bench_dir") as host_dir,
        ):
            host_dir.return_value.__truediv__.return_value.__truediv__.return_value.exists.return_value = False
            list_apps(ctx, benchname=BENCH, json_result=True, fields="bench")
        envelope = json.loads(capsys.readouterr().out)
        assert envelope["result"] == {"bench": BENCH}

    def test_switch_trims_to_the_requested_field(self, real_handler, capsys, tmp_path):
        app = typer.Typer()

        @app.callback()
        def _root(ctx: typer.Context):
            ctx.obj = {"services": MagicMock(), "verbose": False}

        app.command("switch")(switch)
        benches = tmp_path / "sites"
        (benches / BENCH).mkdir(parents=True)

        bench = MagicMock()
        bench.name = BENCH
        bench.bench_config.runtime = BenchRuntime.image
        bench.bench_config.deployments.in_progress = None
        bench.bench_config.deployments.previous = None
        bench.bench_config.deployments.current = None
        bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx"]
        bench.docker_ops.get_services_running_status.return_value = {"frappe": "running", "nginx": "running"}
        bench.workers.compose_file_manager.exists.return_value = False
        bench.workers.compose_file_manager.get_container_names.return_value = {}
        bench.workers.docker_client.compose.get_all_services_status.return_value = []

        with (
            patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches),
            patch("frappe_manager.commands.deploy.Bench") as bench_cls,
            patch("frappe_manager.commands.deploy.DeployOrchestrator"),
        ):
            bench_cls.get_object.return_value = bench
            result = CliRunner().invoke(
                app, ["switch", BENCH, "local/x:tag", "--json", "--fields", "services"]
            )
        assert result.exit_code == 0, result.output
        envelope = json.loads(result.stdout)
        assert set(envelope["result"].keys()) == {"services"}
        assert envelope["result"]["services"] == [
            {"service": "frappe", "state": "running"},
            {"service": "nginx", "state": "running"},
        ]


class TestDomainListFieldsGap:
    """`fmx domain list` is the one command that does NOT apply `--fields` identically to the
    rest: its own no-sites branch calls `_apply_fields` (domain/list.py:47-50), but the ordinary
    branch below it -- reached whenever the bench serves at least one site -- prints the result
    straight away without ever calling `output.set_json_results()`/`_apply_fields` first
    (domain/list.py:59-70). FMX BUG: on a real CLI run `--json` is already set globally from argv
    (commands/__init__.py:459-460), so the envelope still appears, but `result_fields` is never
    populated for this command, so `--fields` is silently a no-op whenever the bench has sites --
    which is every bench except one created with `--bench-only`. Fix: call `_apply_fields(fields)`
    once, before the `if not sites:` branch, the same as every other command's `if json_result:`
    block.
    """

    def test_fields_has_no_effect_once_the_bench_has_a_site(self, real_handler, capsys):
        from frappe_manager.commands.domain.list import list_domains

        bench = MagicMock(name="Bench")
        bench.name = BENCH
        bench.bench_config.sites = {"site-a": SimpleNamespace(alias_domains=[])}
        bench.bench_config.site_names = ["site-a"]
        bench.bench_config.primary_site_or_none.return_value = "site-a"
        bench_cls = MagicMock()
        bench_cls.get_object.return_value = bench
        ctx = SimpleNamespace(obj={"services": MagicMock(), "verbose": False})

        # Simulates the real root callback already having set `--json` globally from argv.
        real_handler.set_json_results()

        with (
            patch("frappe_manager.commands.domain.list.Bench", bench_cls),
            patch("frappe_manager.commands.domain.list.check_bench_migration_required", MagicMock()),
        ):
            list_domains(ctx, benchname=BENCH, json_result=True, fields="site")

        envelope = json.loads(capsys.readouterr().out)
        # Every other command would have kept only "site"; this one keeps everything, because
        # `_apply_fields` was never reached for this branch.
        assert set(envelope["result"][0].keys()) == {"site", "primary", "aliases"}
        assert get_global_output_handler().result_fields is None
