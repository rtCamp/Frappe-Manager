"""`--help --json` answers what fmx can do, as data.

A help page is drawn for a terminal, so an agent discovering fmx either parses a picture or is
handed a hand-written list that rots at the next rename. The whole catalogue is ~97 KB, which is
why the index and one command are separate answers rather than one dump.
"""

import json

import pytest
import typer

from frappe_manager import main as main_module
from frappe_manager.catalog import catalog, every_command, index


def _probe_app() -> typer.Typer:
    app = typer.Typer()
    group = typer.Typer()

    @app.callback()
    def root(json_output: bool = typer.Option(False, "--json")) -> None: ...

    @app.command()
    def greet(name: str, loudly: bool = typer.Option(False, "--loudly")) -> None:
        """Say hello to somebody.

        A second paragraph the summary must not carry.
        """

    @group.command()
    def status(json_output: bool = typer.Option(False, "--json")) -> None:
        """Report what is running."""

    app.add_typer(group, name="tools")
    return app


def _cli(app: typer.Typer):
    return typer.main.get_command(app)


@pytest.mark.unit
class TestTheIndex:
    def test_a_command_says_whether_it_changes_anything_and_answers_as_data(self):
        """The two facts an agent needs before it dares run something it just discovered."""
        rows = {row["name"]: row for row in index(_cli(_probe_app()))}

        assert rows["greet"]["changes"] is True
        assert rows["greet"]["json"] is False
        assert rows["tools status"]["changes"] is False
        assert rows["tools status"]["json"] is True

    def test_the_summary_is_the_first_sentence_not_the_first_line(self):
        """A typer paragraph is ONE source line, so a command that opens with a precondition put
        374 characters into an index whose whole point is being cheap to read."""
        from frappe_manager.catalog import _summary

        class _Help:
            def __init__(self, help_text):
                self.help = help_text

        assert _summary(_Help("Take a bench down. Refuses without --yes when nobody is watching.")) == (
            "Take a bench down."
        )
        assert _summary(_Help("Add alias domains to a bench's site.")) == "Add alias domains to a bench's site."
        assert _summary(_Help("")) == ""

    def test_the_index_carries_the_root_options_too(self):
        """Declared on no command, so an agent reading only the index went back to the rendered
        help page to find `--events` and `--log-level` -- the one thing this exists to stop."""
        from frappe_manager.commands import app

        found = catalog(typer.main.get_command(app), [])

        assert found["global_options"]["events"]["flag"] == "--events"
        assert "log-level" in found["global_options"]

    def test_the_index_carries_concepts_the_rules_above_any_single_command(self):
        """The address grammar and the exit codes live above any one command's schema, so no
        entry states them; an agent that never reads one would misuse `BENCH/all` or mistake a
        declined confirmation (exit 1) for a bad command line (exit 2)."""
        from frappe_manager.commands import app

        found = catalog(typer.main.get_command(app), [])
        concepts = found["concepts"]

        for shape in ("BENCH", "BENCH(/SITE)", "BENCH(/DOMAIN)", "BENCH(/SITE|all)", "BENCH|all"):
            assert shape in concepts["addresses"]
        assert "APP:REF..." in concepts["addresses"]
        assert "DOMAIN..." in concepts["addresses"]
        # The CODES, not their wording: a reader branches on the number, and pinning the sentence
        # makes every rephrasing a test failure. 130 belongs here because an agent that reads it
        # as an unknown failure retries a `fmx ngrok` that ended exactly as asked.
        assert set(concepts["exit_codes"]) == {"0", "1", "2", "130", "143"}
        assert "ngrok" in concepts["exit_codes"]["130"]

    def test_the_summary_comes_from_the_commands_own_docstring(self):
        """A caller pays for the index by the token; the rest is in the entry."""
        rows = {row["name"]: row for row in index(_cli(_probe_app()))}

        assert rows["greet"]["summary"] == "Say hello to somebody."

    def test_a_group_lists_its_commands_by_the_name_you_type(self):
        found = catalog(_cli(_probe_app()), ["tools"])

        assert [row["name"] for row in found["commands"]] == ["tools status"]


@pytest.mark.unit
class TestOneCommand:
    def test_arguments_and_flags_arrive_as_a_json_schema(self):
        found = catalog(_cli(_probe_app()), ["greet"])
        schema = found["input_schema"]

        assert schema["required"] == ["name"]
        assert schema["properties"]["loudly"]["type"] == "boolean"
        assert schema["properties"]["loudly"]["flag"] == "--loudly"

    def test_the_help_option_is_not_an_input(self):
        """It is how you ask the question, never part of the answer's shape."""
        found = catalog(_cli(_probe_app()), ["greet"])

        assert "help" not in found["input_schema"]["properties"]

    def test_a_path_that_names_nothing_is_refused_rather_than_guessed(self):
        assert catalog(_cli(_probe_app()), ["nosuch"]) is None


@pytest.mark.unit
class TestTheRealApp:
    def test_every_command_includes_the_groups_their_options_live_on(self):
        """The docs linter reads this walk; a group's own options are declared nowhere else."""
        from frappe_manager.commands import app

        commands = every_command(typer.main.get_command(app))
        flags = {opt for command in commands for param in command.params for opt in param.opts}

        assert "--events" in flags
        assert "--json" in flags

    def test_an_enum_parameter_keeps_its_choices_rather_than_degrading_to_text(self):
        """An agent picks its argument from `enum`; reporting free text instead is a silent
        downgrade, which is what typer's `bare_type()` produces -- it hands back the annotation's
        STRING for some parameters, so every `issubclass` test quietly fails."""
        from frappe_manager.commands import app

        cli = typer.main.get_command(app)
        service_name = catalog(cli, ["services", "start"])["input_schema"]["properties"]["service_name"]
        environment = catalog(cli, ["create"])["input_schema"]["properties"]["environment"]

        assert service_name["enum"] == ["mariadb", "postgres", "nginx-proxy", "all"]
        assert environment["enum"] == ["prod", "dev"]

    def test_a_command_that_runs_what_you_hand_it_is_never_a_reader(self):
        """`changes: false` tells an agent a command is safe to call speculatively. `shell`,
        `compose` and `code` run whatever they are given, and `services ports` republishes the
        proxy; all four read as readers if the answer is derived from the last word."""
        from frappe_manager.commands import app

        rows = {row["name"]: row for row in index(typer.main.get_command(app))}

        for name in ("shell", "compose", "code", "services ports"):
            assert rows[name]["changes"] is True, name
        for name in ("list", "info", "ssl list", "maintenance status"):
            assert rows[name]["changes"] is False, name

    def test_the_index_costs_a_fraction_of_the_whole_catalogue(self):
        """Why addressing exists: the full dump is ~97 KB, a quarter of a small context window."""
        from frappe_manager.commands import app

        cli = typer.main.get_command(app)
        rows = index(cli)
        whole = sum(len(json.dumps(catalog(cli, row["name"].split()))) for row in rows)

        assert len(json.dumps(rows)) * 4 < whole


@pytest.mark.unit
class TestTheCommandLine:
    def test_the_path_stops_at_the_first_option(self, monkeypatch):
        """`fmx ssl add --help --json` asks about `ssl add`, never about `--help`."""
        monkeypatch.setattr("sys.argv", ["fmx", "ssl", "add", "--help", "--json"])

        assert main_module._argv_command_path() == ["ssl", "add"]

    def test_help_is_recognised_in_either_spelling(self, monkeypatch):
        monkeypatch.setattr("sys.argv", ["fmx", "list", "-h", "--json"])

        assert main_module._argv_asks_for_help() is True

    def test_a_help_after_a_double_dash_belongs_to_the_child(self, monkeypatch):
        """`fmx shell mybench -- --help` asks the container, not fmx."""
        monkeypatch.setattr("sys.argv", ["fmx", "shell", "mybench", "--", "--help", "--json"])

        assert main_module._argv_asks_for_help() is False
