"""`fm delete` when a bench holds several sites: the guards, and what they say.

A bench used to be its single site, so `fm delete shop` destroyed exactly what was typed. It can
now serve N sites, and the rule these tests pin is: the operator types the name back only when the
command destroys MORE than the address named.

    fm delete shop         (3 sites)   one word, three sites die   -> --all-sites AND the name typed
    fm delete shop         (1 site)    what was typed              -> the existing yes/no
    fm delete shop/a.x.com             exactly what was typed      -> the existing yes/no

Black-box through the CLI, because the exit code and the message are the contract an operator
meets, and because a guard asserted by calling a helper is a guard that can stop being wired up.

The engine half is mocked: `Bench.site_schemas`, `Bench.remove_site` and
`BenchService.delete_bench` are what this surface drives, and driving them for real would need
docker. `_Schema` stands in for `SiteSchema` so a failure here is always about the CLI.
"""

import json

from dataclasses import dataclass
from importlib import import_module
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.site_manager.bench_config import DatabaseEngine

# `frappe_manager.commands` re-exports the `delete` FUNCTION under the same name, shadowing the
# module, so the module has to be imported explicitly to patch its globals.
delete_cmd = import_module("frappe_manager.commands.delete")

runner = CliRunner()

BENCH = "shop"
SITE_A = "a.example.com"
SITE_B = "b.example.com"


@dataclass(frozen=True)
class _Schema:
    """Stand-in for `SiteSchema`, the value `Bench.site_schemas()` yields per site on disk.

    `external_host` None means the schema is on one of fm's own servers and fm may drop it; set
    means a server fm does not own. `schema` None means site_config.json could not be read.
    `engine` selects which of fm's own servers a droppable schema lives on, and is meaningless
    once `external_host` is set.
    """

    site: str
    schema: str | None = None
    external_host: str | None = None
    engine: DatabaseEngine = DatabaseEngine.mariadb
    absent: bool = False

    @property
    def droppable(self) -> bool:
        return self.schema is not None and self.external_host is None

    @property
    def unreadable(self) -> bool:
        return self.schema is None


def _said(result) -> str:
    """`result.output` with rich's box drawing and line wrapping flattened.

    Same helper, and for the same reason, as `tests/unit/cli/test_address_argument.py`: typer draws
    a parameter refusal in an 80-column bordered box and rich word-wraps every other message, so an
    asserted phrase long enough to cross the boundary otherwise depends on terminal width rather
    than on what fm said.
    """
    text = result.output.replace("│", " ").replace("┃", " ").replace("╭", " ").replace("╮", " ")
    text = text.replace("╰", " ").replace("╯", " ").replace("─", " ")
    return " ".join(text.split())


def _app():
    app = typer.Typer()
    app.command("delete")(delete_cmd.delete)
    return app


def _bench_on_disk(root, sites):
    """A bench directory whose `[sites]` table records `sites`, which is what the address callback
    validates a `BENCH/SITE` address against."""
    (root / BENCH).mkdir(parents=True)
    body = f'name = "{BENCH}"\ndeveloper_mode = false\nadmin_tools = false\nenvironment = "prod"\n'
    body += "".join(f'\n[sites."{site}"]\n' for site in sites)
    (root / BENCH / "bench_config.toml").write_text(body)


class _Run:
    """One `fm delete` invocation: what it printed, and what it did in the order it did it."""

    def __init__(self, result, calls):
        self.result = result
        self.calls = calls

    @property
    def said(self) -> str:
        return _said(self.result)

    def index(self, name: str) -> int:
        """Position of the first `name` call, or -1. Ordering is asserted on these, never on
        `assert_called`, so "it prompted, THEN removed" is checkable."""
        for position, (what, _) in enumerate(self.calls):
            if what == name:
                return position
        return -1

    def payload(self, name: str):
        return next(payload for what, payload in self.calls if what == name)


def _run(argv, *, root, sites, schemas=None, answer=None, config_readable=True, interactive=True):
    """Invoke `fm delete` with the engine and the prompt recorded instead of performed."""
    handler = get_global_output_handler()
    calls: list[tuple[str, object]] = []

    if schemas is None:
        schemas = [_Schema(site, f"fm_{site.replace('.', '_')}") for site in sites]

    def _site_schemas():
        calls.append(("site_schemas", None))
        return list(schemas)

    def _remove_site(site, **kwargs):
        calls.append(("remove_site", (site, kwargs)))
        return True

    def _delete_bench(bench_name, **kwargs):
        calls.append(("delete_bench", (bench_name, kwargs)))
        return True

    def _prompt(**kwargs):
        calls.append(("prompt", kwargs))
        # No answer configured means the test does not expect a question; the empty string is the
        # answer that removes nothing, so an unexpected prompt cannot pass as consent.
        return "" if answer is None else answer

    bench = MagicMock(name="Bench")
    bench.site_schemas.side_effect = _site_schemas
    bench.remove_site.side_effect = _remove_site
    # `_single_site_schema`/`_site_backup_paths` now run on every `BENCH/SITE` delete, not only
    # under `--json` (B139's card gained the same facts the document already had), so a MagicMock
    # bench needs a real `sites_dir` and a `bench_config` that answers like an empty one instead
    # of crashing on `json.loads(MagicMock())` or unpacking a MagicMock as `deployments.history`.
    bench.sites_dir = root / BENCH / "sites"
    bench.bench_config = MagicMock(name="BenchConfig")
    bench.bench_config.deployments = None
    bench.bench_config.get_database_config.return_value = None
    bench.bench_config.get_database.return_value.type = DatabaseEngine.mariadb

    service = MagicMock(name="BenchService")
    service.delete_bench.side_effect = _delete_bench
    if config_readable:
        service.get_bench.return_value = bench
    else:
        service.get_bench.side_effect = FileNotFoundError("bench_config.toml")

    with (
        patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", root),
        patch.object(delete_cmd, "BenchService", return_value=service),
        patch.object(handler, "prompt_ask", side_effect=_prompt),
        # A handler that answers prompts is an INTERACTIVE one. Left at the runner's default it
        # reported non-interactive while still answering, and delete now refuses up front in that
        # state rather than destroying containers and then discovering it cannot ask.
        patch.object(handler, "is_interactive", return_value=interactive),
    ):
        result = runner.invoke(_app(), argv, obj={"services": MagicMock(), "verbose": False})

    return _Run(result, calls)


@pytest.fixture
def one_site(tmp_path):
    root = tmp_path / "sites"
    _bench_on_disk(root, [SITE_A])
    return root


@pytest.fixture
def two_sites(tmp_path):
    root = tmp_path / "sites"
    _bench_on_disk(root, [SITE_A, SITE_B])
    return root


# ----------------------------------------------------------------- the stand-in is faithful


@pytest.mark.parametrize(
    ("schema", "external_host"),
    [
        ("fm_a_example_com_9f2c", None),
        ("prod_erp", "rds.internal"),
        (None, None),
        (None, "rds.internal"),
    ],
)
def test_the_schema_stand_in_agrees_with_the_real_one(schema, external_host):
    """A stand-in that drifts turns every assertion in this file into a tautology. Pinned on the
    truth table rather than the field list, because which of the three groups a site falls in is
    the whole of what `fm delete` reads off a `SiteSchema`."""
    from frappe_manager.site_manager.site import SiteSchema

    real = SiteSchema(site=SITE_A, schema=schema, external_host=external_host)
    stub = _Schema(SITE_A, schema, external_host)

    assert (stub.droppable, stub.unreadable) == (real.droppable, real.unreadable)


# ------------------------------------------------- a bench with one site is unchanged


def test_a_one_site_bench_with_yes_still_deletes(one_site):
    """The teardown script that exists today. `--yes` and nothing else must keep working."""
    run = _run([BENCH, "--yes"], root=one_site, sites=[SITE_A])
    bench_name, kwargs = run.payload("delete_bench")
    assert run.result.exit_code == 0
    assert bench_name == BENCH
    assert kwargs["yes"] is True


def test_a_one_site_bench_is_never_told_to_pass_all_sites(one_site):
    run = _run([BENCH, "--yes"], root=one_site, sites=[SITE_A])
    assert "--all-sites" not in run.said


def test_a_one_site_bench_is_also_asked_to_type_its_name(one_site):
    """The typed-name ceremony covers EVERY whole-bench deletion now, single-site included:
    a y/N cannot catch the wrong-bench / wrong-terminal accident. The typed name replaces
    `remove_bench`'s own yes/no (yes=True), exactly as on the multi-site path."""
    run = _run([BENCH], root=one_site, sites=[SITE_A], answer=BENCH)
    assert "Type the bench name" in run.payload("prompt")["prompt"]
    assert run.payload("delete_bench")[1]["yes"] is True


def test_a_one_site_bench_shows_the_plan_before_the_ceremony(one_site):
    run = _run([BENCH], root=one_site, sites=[SITE_A], answer=BENCH)
    assert f"permanently delete bench '{BENCH}'" in run.said


@pytest.mark.parametrize("answer", ["", "no", "yes", "Shop"])
def test_a_one_site_bench_declines_on_anything_but_its_own_name(one_site, answer):
    """A bare Enter is a decline too: the typed-name ceremony has no yes/no default to fall
    back on, so anything other than the exact name -- including an empty answer -- must leave
    the bench on disk and exit non-zero, the same rule the multi-site `--all-sites` ceremony
    follows."""
    run = _run([BENCH], root=one_site, sites=[SITE_A], answer=answer)
    assert run.index("delete_bench") == -1
    assert run.result.exit_code != 0


def test_dry_run_prints_the_plan_and_deletes_nothing(one_site):
    run = _run([BENCH, "--dry-run"], root=one_site, sites=[SITE_A])
    assert f"permanently delete bench '{BENCH}'" in run.said
    assert "Dry run: nothing deleted" in run.said
    assert run.index("prompt") == -1
    assert run.index("delete_bench") == -1
    assert run.result.exit_code == 0


def _json_result(output_text: str) -> dict:
    """The one JSON document on stdout, after whatever prose the command also printed."""
    start = output_text.index("{")
    return json.JSONDecoder().raw_decode(output_text[start:])[0]["result"]


def test_dry_run_json_reports_a_droppable_schema_as_droppable(one_site):
    """`--dry-run --json` must carry the same `_database_rows` fact `--dry-run` alone shows in
    prose: a droppable schema names its engine, which only a droppable row carries."""
    schemas = [_Schema(SITE_A, "fm_shop_schema")]
    run = _run([BENCH, "--dry-run", "--json"], root=one_site, sites=[SITE_A], schemas=schemas)

    assert run.result.exit_code == 0, run.result.output
    payload = _json_result(run.result.output)
    (row,) = payload["database"]
    assert row == {"site": SITE_A, "schema": "fm_shop_schema", "engine": "mariadb"}


def test_dry_run_json_adds_the_directory_size_and_what_else_goes(one_site):
    """The card has always said the bench directory's size and that containers, the workspace
    and certificates go too (`_blast_radius`'s fixed trailer); `--json` carried neither. B139."""
    from frappe_manager import CLI_BENCHES_DIRECTORY
    from frappe_manager.utils.prune import dir_size

    run = _run([BENCH, "--dry-run", "--json"], root=one_site, sites=[SITE_A])
    payload = _json_result(run.result.output)

    assert payload["dir_bytes"] == dir_size(CLI_BENCHES_DIRECTORY / BENCH)
    assert payload["removes"] == ["containers", "workspace", "certificates"]


# ------------------------------------------------- J3: the db-flag tri-state, single-site


def test_a_plain_dry_run_with_delete_fm_managed_db_names_the_schema_dropped(one_site):
    """Same wording the multi-site `--all-sites` tests pin below, on the plain single-BENCH
    path that never sets `--all-sites` at all."""
    run = _run([BENCH, "--dry-run", "--delete-fm-managed-db"], root=one_site, sites=[SITE_A])
    assert "1 schema dropped" in run.said


def test_no_delete_fm_managed_db_against_fmxs_own_schema_is_named_kept(one_site):
    """The OTHER "kept" branch: an fm-owned, droppable schema kept by the flag, not the
    external-server branch the existing "kept" tests all cover."""
    run = _run([BENCH, "--dry-run", "--no-delete-fm-managed-db"], root=one_site, sites=[SITE_A])
    assert "1 schema kept" in run.said
    assert "--delete-fm-managed-db drops" in run.said
    assert "external" not in run.said


def test_neither_flag_given_is_reported_as_undecided(one_site):
    run = _run([BENCH, "--dry-run"], root=one_site, sites=[SITE_A])
    assert "1 schema undecided" in run.said
    assert "you will be asked" in run.said


def test_the_undecided_flag_refuses_a_non_interactive_run_before_touching_anything(one_site):
    """delete.py:535-540: distinct from the address+--all-sites contradiction above (that one
    fires on the PARSED address with a plain `typer.Exit(2)`; this one fires on the schemas read
    off disk, as `MissingArgumentError`, whose OWN `exit_code` is 2 -- this bare test app has no
    top-level handler to turn that into the process's exit code the way `fmx` itself does, so the
    class attribute is what is pinned here, same as the real CLI reads it off the exception.
    Also distinct from the plain `--dry-run` case above: no `--dry-run` here, so without the
    refusal this would have gone on to actually remove something."""
    from frappe_manager.exceptions import MissingArgumentError

    run = _run([BENCH], root=one_site, sites=[SITE_A], interactive=False)

    assert isinstance(run.result.exception, MissingArgumentError)
    assert run.result.exception.exit_code == 2
    assert "nothing has said what to do with them" in str(run.result.exception)
    assert run.index("remove_site") == -1
    assert run.index("delete_bench") == -1


def test_a_bench_with_no_sites_left_deletes_without_all_sites(one_site):
    """A half-finished create leaves a bench with no site directories, and that is precisely the
    bench that needs deleting. The guard counts sites, so nothing to count gates nothing."""
    run = _run([BENCH, "--yes"], root=one_site, sites=[SITE_A], schemas=[])
    assert run.index("delete_bench") >= 0
    assert run.result.exit_code == 0


def test_an_unloadable_bench_config_deletes_without_all_sites(one_site):
    """`delete_bench` exists to clean up a bench that will not load. Its sites cannot be
    enumerated, so the guard must not be the thing that makes the cleanup impossible."""
    run = _run([BENCH, "--yes"], root=one_site, sites=[SITE_A], config_readable=False)
    assert run.index("delete_bench") >= 0
    assert run.result.exit_code == 0


# ------------------------------------------------------ N sites needs --all-sites


def test_a_multi_site_bench_is_refused_without_all_sites(two_sites):
    run = _run([BENCH, "--yes"], root=two_sites, sites=[SITE_A, SITE_B])
    assert run.result.exit_code == 1
    assert run.index("delete_bench") == -1


def test_the_refusal_names_every_site_it_would_have_destroyed(two_sites):
    """Naming the count is not enough: the operator has to recognise what is in the blast radius,
    and one of those names is how they notice they addressed the wrong bench."""
    said = _run([BENCH, "--yes"], root=two_sites, sites=[SITE_A, SITE_B]).said
    assert SITE_A in said
    assert SITE_B in said


def test_the_refusal_names_the_flag_that_unblocks_it(two_sites):
    said = _run([BENCH, "--yes"], root=two_sites, sites=[SITE_A, SITE_B]).said
    assert "--all-sites" in said


def test_the_refusal_offers_the_single_site_address_as_the_other_way_out(two_sites):
    """An operator who meant one site should not have to go and look the syntax up."""
    said = _run([BENCH, "--yes"], root=two_sites, sites=[SITE_A, SITE_B]).said
    assert f"fmx delete {BENCH}/{SITE_A}" in said


def test_a_multi_site_bench_with_all_sites_and_yes_deletes(two_sites):
    run = _run([BENCH, "--all-sites", "--yes"], root=two_sites, sites=[SITE_A, SITE_B])
    bench_name, kwargs = run.payload("delete_bench")
    assert run.result.exit_code == 0
    assert bench_name == BENCH
    assert kwargs["yes"] is True
    assert run.index("prompt") == -1


# ------------------------------------------------------- typing the bench name


def test_all_sites_without_yes_asks_for_the_bench_name(two_sites):
    run = _run([BENCH, "--all-sites"], root=two_sites, sites=[SITE_A, SITE_B], answer=BENCH)
    assert "Type the bench name" in run.payload("prompt")["prompt"]


def test_the_question_offers_no_choices_so_a_keypress_cannot_answer_it(two_sites):
    """A yes/no list is one arrow key. The whole point of this guard is that the name is typed."""
    run = _run([BENCH, "--all-sites"], root=two_sites, sites=[SITE_A, SITE_B], answer=BENCH)
    assert run.payload("prompt").get("choices") is None


def test_the_question_names_the_flag_that_answers_it_without_a_terminal(two_sites):
    run = _run([BENCH, "--all-sites"], root=two_sites, sites=[SITE_A, SITE_B], answer=BENCH)
    assert "--yes" in run.payload("prompt")["required_flag"]


def test_the_right_name_proceeds(two_sites):
    run = _run([BENCH, "--all-sites"], root=two_sites, sites=[SITE_A, SITE_B], answer=BENCH)
    assert run.result.exit_code == 0
    assert run.index("prompt") < run.index("delete_bench")


def test_the_typed_name_replaces_the_yes_no_question_rather_than_adding_to_it(two_sites):
    """`remove_bench` asks its own yes/no. Asking twice about one decision trains the operator to
    answer without reading, so the name having been typed is handed on exactly as --yes is."""
    run = _run([BENCH, "--all-sites"], root=two_sites, sites=[SITE_A, SITE_B], answer=BENCH)
    assert run.payload("delete_bench")[1]["yes"] is True


@pytest.mark.parametrize("answer", ["", "yes", "y", "no", "Shop", "shop.localhost", "shop/a.example.com"])
def test_a_wrong_answer_removes_nothing(two_sites, answer):
    run = _run([BENCH, "--all-sites"], root=two_sites, sites=[SITE_A, SITE_B], answer=answer)
    assert run.index("delete_bench") == -1
    assert run.index("remove_site") == -1
    assert run.result.exit_code == 1


def test_a_wrong_answer_says_what_went_wrong_and_that_nothing_happened(two_sites):
    said = _run([BENCH, "--all-sites"], root=two_sites, sites=[SITE_A, SITE_B], answer="nope").said
    assert "not the bench name" in said
    assert "nothing was removed" in said.lower()


def test_surrounding_whitespace_in_the_typed_name_is_tolerated(two_sites):
    """A pasted name carries a trailing space. That is the right answer, typed clumsily."""
    run = _run([BENCH, "--all-sites"], root=two_sites, sites=[SITE_A, SITE_B], answer=f"  {BENCH}  ")
    assert run.index("delete_bench") >= 0


# ---------------------------------------------------------------- the blast radius


def test_the_sites_are_enumerated_before_the_question_is_asked(two_sites):
    """The radius is read off disk first; a question asked before fm knows the answer is theatre."""
    run = _run([BENCH, "--all-sites"], root=two_sites, sites=[SITE_A, SITE_B], answer="no")
    assert run.index("site_schemas") < run.index("prompt")


def test_the_blast_radius_names_the_bench_and_counts_its_sites(two_sites):
    said = _run([BENCH, "--all-sites", "--delete-fm-managed-db"], root=two_sites, sites=[SITE_A, SITE_B], answer="no").said
    assert f"permanently delete bench '{BENCH}'" in said
    assert f"2 sites {SITE_A}, {SITE_B}" in said


def test_the_blast_radius_names_the_schemas_it_will_drop(two_sites):
    schemas = [_Schema(SITE_A, "fm_a_example_com_9f2c"), _Schema(SITE_B, "fm_b_example_com_1d4e")]
    said = _run([BENCH, "--all-sites", "--delete-fm-managed-db"], root=two_sites, sites=[SITE_A, SITE_B], schemas=schemas, answer="no").said
    assert "2 schemas dropped" in said
    # Tied to the schema list itself, not merely present somewhere in the output: this is the
    # server BOTH dropped schemas share, reported next to the names that are actually leaving it.
    assert "fm_a_example_com_9f2c, fm_b_example_com_1d4e (mariadb)" in said


def test_the_blast_radius_names_each_schemas_own_server_when_engines_differ(two_sites):
    """A bench spanning both engines: one trailing label would misattribute a schema to the
    wrong server, so a mixed set names each schema's server next to it instead."""
    schemas = [
        _Schema(SITE_A, "fm_a_example_com_9f2c", engine=DatabaseEngine.mariadb),
        _Schema(SITE_B, "fm_b_example_com_1d4e", engine=DatabaseEngine.postgres),
    ]
    said = _run([BENCH, "--all-sites", "--delete-fm-managed-db"], root=two_sites, sites=[SITE_A, SITE_B], schemas=schemas, answer="no").said
    assert "2 schemas dropped" in said
    assert "fm_a_example_com_9f2c (mariadb), fm_b_example_com_1d4e (postgres)" in said


def test_the_blast_radius_says_the_containers_and_workspace_go_too(two_sites):
    """The parts that have no per-site half. Leaving them implicit is how a bench-wide delete gets
    mistaken for the sum of its sites."""
    said = _run([BENCH, "--all-sites", "--delete-fm-managed-db"], root=two_sites, sites=[SITE_A, SITE_B], answer="no").said
    assert "containers, workspace, certificates" in said


def test_an_external_schema_is_named_as_kept_with_its_host(two_sites):
    """An external schema is never dropped and never asked about, so saying so here is the only
    way the operator learns it survives the delete and is theirs to clean up."""
    schemas = [_Schema(SITE_A, "fm_a_example_com_9f2c"), _Schema(SITE_B, "prod_erp", "rds.internal")]
    said = _run([BENCH, "--all-sites", "--delete-fm-managed-db"], root=two_sites, sites=[SITE_A, SITE_B], schemas=schemas, answer="no").said
    assert "1 schema kept" in said
    assert "prod_erp on rds.internal" in said
    assert "external, not fmx's" in said


def test_an_external_schema_is_not_counted_among_the_dropped(two_sites):
    """An external schema must never be rendered the way a dropped one is -- tagged with the
    engine of one of fm's own servers -- regardless of which engine that would name, because that
    would tell the operator fm is about to drop a schema it has already said it will leave alone."""
    schemas = [_Schema(SITE_A, "fm_a_example_com_9f2c"), _Schema(SITE_B, "prod_erp", "rds.internal")]
    said = _run([BENCH, "--all-sites", "--delete-fm-managed-db"], root=two_sites, sites=[SITE_A, SITE_B], schemas=schemas, answer="no").said
    assert "1 schema dropped" in said
    assert f"prod_erp ({DatabaseEngine.mariadb.value})" not in said
    assert f"prod_erp ({DatabaseEngine.postgres.value})" not in said


def test_an_unreadable_schema_is_reported_as_unreadable(two_sites):
    """`schema is None` means site_config.json could not be read: fm cannot drop a name it does not
    know and cannot promise it is gone. That is exactly the case that orphans a schema."""
    schemas = [_Schema(SITE_A, "fm_a_example_com_9f2c"), _Schema(SITE_B)]
    said = _run([BENCH, "--all-sites", "--delete-fm-managed-db"], root=two_sites, sites=[SITE_A, SITE_B], schemas=schemas, answer="no").said
    assert "1 schema unreadable" in said
    assert SITE_B in said
    assert "may be left behind" in said


def test_an_unreadable_schema_is_counted_as_neither_dropped_nor_kept(two_sites):
    schemas = [_Schema(SITE_A, "fm_a_example_com_9f2c"), _Schema(SITE_B)]
    said = _run([BENCH, "--all-sites", "--delete-fm-managed-db"], root=two_sites, sites=[SITE_A, SITE_B], schemas=schemas, answer="no").said
    assert "1 schema dropped" in said
    assert "kept" not in said


# ------------------------------------------------------------- fm delete BENCH/SITE


def test_an_address_removes_that_site_and_not_the_bench(one_site):
    run = _run([f"{BENCH}/{SITE_A}", "--yes"], root=one_site, sites=[SITE_A])
    site, _ = run.payload("remove_site")
    assert site == SITE_A
    assert run.index("delete_bench") == -1
    assert run.result.exit_code == 0


def test_an_address_needs_no_all_sites_even_on_a_multi_site_bench(two_sites):
    """The address names exactly one thing, so it IS the acknowledgement."""
    run = _run([f"{BENCH}/{SITE_A}", "--yes"], root=two_sites, sites=[SITE_A, SITE_B])
    assert run.payload("remove_site")[0] == SITE_A
    assert "--all-sites" not in run.said


def test_an_address_never_enumerates_the_other_sites(two_sites):
    """Proof the multi-site guard is SKIPPED on this path rather than merely satisfied by it."""
    run = _run([f"{BENCH}/{SITE_A}", "--yes"], root=two_sites, sites=[SITE_A, SITE_B])
    assert run.index("site_schemas") == -1


def test_an_address_combined_with_all_sites_is_refused(two_sites):
    run = _run([f"{BENCH}/{SITE_A}", "--all-sites", "--yes"], root=two_sites, sites=[SITE_A, SITE_B])
    assert run.result.exit_code == 2
    assert run.index("remove_site") == -1
    assert run.index("delete_bench") == -1


def test_the_contradiction_says_the_address_already_names_one_site(two_sites):
    """Refusing without saying which half to drop leaves the operator guessing which one fm
    believed, and one of those guesses deletes the whole bench."""
    said = _run([f"{BENCH}/{SITE_A}", "--all-sites", "--yes"], root=two_sites, sites=[SITE_A, SITE_B]).said
    assert "already names exactly one site" in said
    assert f"{BENCH}/{SITE_A}" in said
    assert "--all-sites" in said


def test_an_address_asks_the_yes_no_question_not_for_a_typed_name(two_sites):
    run = _run([f"{BENCH}/{SITE_A}"], root=two_sites, sites=[SITE_A, SITE_B], answer="yes")
    asked = run.payload("prompt")
    assert asked["choices"] == ["yes", "no"]
    assert asked["default"] == "no"
    assert SITE_A in asked["prompt"]


def test_declining_the_site_removal_removes_nothing(two_sites):
    """Declining exits non-zero: the command was asked to delete and did not, and a script must
    be able to tell that from a completed deletion. The non-interactive refusal already exits 1,
    so a human saying no cannot exit 0 for the same outcome."""
    run = _run([f"{BENCH}/{SITE_A}"], root=two_sites, sites=[SITE_A, SITE_B], answer="no")
    assert run.index("remove_site") == -1
    assert run.result.exit_code == 1


def test_the_operator_is_told_the_rest_of_the_bench_survives(two_sites):
    """`fm delete` has always meant "the bench is gone". The one-site form does not, and that
    difference has to be on screen before the question, not learned afterwards."""
    said = _run([f"{BENCH}/{SITE_A}"], root=two_sites, sites=[SITE_A, SITE_B], answer="no").said
    assert "other sites keep running" in said


# --------------------------------------------------------------- the database choice


def test_the_database_choice_reaches_a_single_site_removal(one_site):
    run = _run([f"{BENCH}/{SITE_A}", "--yes", "--no-delete-fm-managed-db"], root=one_site, sites=[SITE_A])
    # `delete_backups` rides along on the same call: off unless asked, because dropping the site's
    # deploy-history rows is what makes its dumps unreachable by prune, and a dump is a last copy.
    assert run.payload("remove_site")[1] == {"delete_fm_managed_db": False, "delete_backups": False}


def test_asking_for_the_dumps_reaches_the_single_site_removal(one_site):
    run = _run([f"{BENCH}/{SITE_A}", "--yes", "--delete-backups"], root=one_site, sites=[SITE_A])
    assert run.payload("remove_site")[1]["delete_backups"] is True


def test_the_database_choice_stays_bench_wide_and_tri_state(one_site):
    """Neither flag passed stays None, which is what makes fm ask. It is deliberately not per-site:
    the only sites it can apply to are the fm-managed ones."""
    run = _run([BENCH, "--yes"], root=one_site, sites=[SITE_A])
    assert run.payload("delete_bench")[1]["delete_fm_managed_db"] is None


def test_the_database_choice_reaches_a_bench_wide_delete(one_site):
    run = _run([BENCH, "--yes", "--delete-fm-managed-db"], root=one_site, sites=[SITE_A])
    assert run.payload("delete_bench")[1]["delete_fm_managed_db"] is True


# ------------------------------------------------------------------- the help surface


def test_the_help_documents_the_address():
    said = _said(runner.invoke(_app(), ["--help"]))
    assert "bench/site" in said


def test_the_help_says_what_all_sites_is_for():
    said = _said(runner.invoke(_app(), ["--help"]))
    assert "--all-sites" in said
    assert "more than one site" in said


# ------------------------------------------------------- the images a bake left behind


def _deployed(root, bench: str, *, current: str, nginx: str | None = None, apps_from: str | None = None):
    """A bench on disk whose deploy record names an image, which is what `_baked_images` reads."""
    (root / bench).mkdir(parents=True, exist_ok=True)
    body = f'name = "{bench}"\ndeveloper_mode = false\nadmin_tools = false\nenvironment = "prod"\n'
    if apps_from:
        body += f'apps_from = "{apps_from}"\n'
    body += f'\n[deployments.current]\napp_image = "{current}"\n'
    if nginx:
        body += f'nginx_image = "{nginx}"\n'
    body += f'\n[sites."{SITE_A}"]\n'
    (root / bench / "bench_config.toml").write_text(body)


def _images_for(root, bench_name: str, labelled: dict[str, str | None]) -> list[str]:
    """`_baked_images` against benches on disk, with the daemon's label answers supplied.

    `labelled` is {app image: its fm.nginx.image, or None}, which is what the daemon carries for
    an image fm baked from this bench.
    """

    def _images(label=None):
        if label != f"fm.bench={bench_name}":
            return []
        return [
            {"Repository": image.rsplit(":", 1)[0], "Tag": image.rsplit(":", 1)[1]} for image in labelled
        ]

    bench = MagicMock(name="Bench")
    bench.name = bench_name
    bench.docker_client.images.side_effect = _images
    bench.docker_client.image_labels.side_effect = lambda image: (
        {"fm.nginx.image": labelled[image]} if labelled.get(image) else {}
    )
    with patch.object(delete_cmd, "CLI_BENCHES_DIRECTORY", root):
        return delete_cmd._baked_images(bench)


def test_an_image_another_bench_runs_is_never_removed(tmp_path):
    """`fmx switch` can point a second bench at the image this one baked, so the bake label is
    ownership of the BUILD, not permission to destroy: removing it takes a running bench's code."""
    root = tmp_path / "sites"
    _deployed(root, BENCH, current="local/shared:1")
    _deployed(root, "neighbour", current="local/shared:1")

    images = _images_for(root, BENCH, {"local/shared:1": "local/shop-nginx:1"})

    assert images == ["local/shop-nginx:1"]


def test_an_image_another_bench_was_seeded_from_is_never_removed(tmp_path):
    """`apps_from` is in `prune_releases`'s protected set for the same reason: a bench built from
    an image still needs it even though no deployment points at it."""
    root = tmp_path / "sites"
    _deployed(root, BENCH, current="local/seed:1")
    _deployed(root, "neighbour", current="local/other:1", apps_from="local/seed:1")

    assert _images_for(root, BENCH, {"local/seed:1": None}) == []


def test_a_neighbour_whose_config_cannot_be_read_stops_every_removal(tmp_path):
    """The direction that matters: an unreadable neighbour must not SHRINK the in-use set, because
    the image it would have claimed is exactly the one that then gets destroyed."""
    root = tmp_path / "sites"
    _deployed(root, BENCH, current="local/shop:1")
    (root / "broken").mkdir(parents=True)
    (root / "broken" / "bench_config.toml").write_text("name = [this is not toml\n")

    assert _images_for(root, BENCH, {"local/shop:1": None}) == []


def test_the_companion_comes_from_the_label_not_from_the_name(tmp_path):
    """A name rebuilt from another image's name is a guess; the pair is recorded on the artifact,
    so a companion the operator named with --nginx-image is still found."""
    root = tmp_path / "sites"
    _deployed(root, BENCH, current="local/shop:2")

    images = _images_for(root, BENCH, {"local/shop:2": "registry.example.com/custom-web:7"})

    assert images == ["local/shop:2", "registry.example.com/custom-web:7"]


def test_a_bench_that_baked_nothing_asks_the_daemon_once_and_stops(tmp_path):
    """No labelled image means nothing to pair or protect, and no reason to inspect anything."""
    root = tmp_path / "sites"
    _deployed(root, BENCH, current="local/shop:1")
    bench = MagicMock(name="Bench")
    bench.name = BENCH
    bench.docker_client.images.return_value = []

    with patch.object(delete_cmd, "CLI_BENCHES_DIRECTORY", root):
        assert delete_cmd._baked_images(bench) == []

    bench.docker_client.image_labels.assert_not_called()


def test_without_the_flag_nothing_asks_the_daemon_for_images(one_site):
    """A plain delete must not grow a reason to resolve images it will never touch."""
    with patch.object(delete_cmd, "_baked_images") as baked:
        _run([BENCH, "--yes", "--no-delete-fm-managed-db"], root=one_site, sites=[SITE_A])

    baked.assert_not_called()
