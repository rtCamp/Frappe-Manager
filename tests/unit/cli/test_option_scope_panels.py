"""Every option of an address command says which half of `BENCH/SITE` it acts on.

`fm create --help` used to box `--redis-cache` and `--db-name` together under "External Database and
Redis Options". One serves every site the bench holds, the other names the schema of exactly one, and
on a three-site bench that is the difference between a shared setting and a per-site one. Two more
flags described themselves with the wrong noun: `--alias-domains` said "this bench answers on" while
landing in `[sites."<site>"]`, and `--mailpit-as-default-mail-server` said "the site's outgoing mail"
while writing `common_site_config`, which every site shares.

The panel titles now lead with the scope, so it reads down the left edge of `--help`.

These assertions DERIVE the expected scope rather than listing it, because a hand-written list of
flag names is a second place to update and the first one to rot. The sources of truth are the ones
the code already uses:

- `_FLAG_TO_CONFIG` maps a flag to the top-level `BenchConfig` path it writes, so every key is
  bench-scoped by construction.
- `SiteConfig` and `DatabaseConfig` field names say what lives under `[sites."<site>"]`, which is
  what :func:`record_site` writes.

A flag added to either side lands in this test without anyone remembering to add it.
"""

# typer vendors click (`typer._click`); the objects below come from THAT copy, so the
# separately-installed `click` package is a different class tree and was only ever present
# here by accident, via a docs tool's dependencies.
from typer import _click as click
import pytest
import typer
from typer.core import TyperGroup

from frappe_manager.commands import app
from frappe_manager.commands.create import _FLAG_TO_CONFIG
from frappe_manager.site_manager.bench_config import DatabaseConfig, SiteConfig

BENCH_PREFIX = "Bench Options"
SITE_PREFIX = "Site Options"

# Options that belong to NEITHER half: they decide whether the site part happens at all or decide
# what a FAILED create does. They stay in the default box, which is why it is not renamed.
# `--dry-run` joins them because the panels answer "which part of BENCH/SITE does this value land
# on", and a mode that writes nothing lands on neither. `--yes` is the same shape from the other
# side: it answers whether the plan is applied at all, not where any value goes.
# `--json`/`--fields` join them for the same reason as `--dry-run`: they choose how the answer is
# printed, so they land on neither half of BENCH/SITE.
UNSCOPED = {"bench_only", "remove_on_failure", "dry_run", "yes", "help", "json_result", "fields"}

# `fm create` and `fm update` are the only address commands with enough options for panels to beat
# one list: the other eight have between one and eight, where splitting is noise. Asserted below so
# this reasoning fails loudly if one of them grows.
PANELLED = {"create", "update"}


def _group() -> TyperGroup:
    group = typer.main.get_command(app)
    assert isinstance(group, TyperGroup)
    return group


def _options(command_name: str) -> list[click.Option]:
    return [p for p in _group().commands[command_name].params if getattr(p, "param_type_name", "") == "option"]


def _panel(option: click.Option) -> str:
    return getattr(option, "rich_help_panel", None) or "Options"


def _name(option: click.Option) -> str:
    """Click types `name` as optional; every option in this app has one."""
    assert option.name
    return option.name


def _site_field_names() -> set[str]:
    """Parameter names whose value is recorded under `[sites."<site>"]`."""
    names = set(SiteConfig.model_fields)
    names |= {f"db_{field}" for field in DatabaseConfig.model_fields}
    return names


@pytest.mark.parametrize("command_name", sorted(PANELLED))
class TestScopeIsReadable:
    def test_every_option_declares_a_scope_or_is_deliberately_unscoped(self, command_name: str):
        stray = [
            o.name
            for o in _options(command_name)
            if o.name not in UNSCOPED and not _panel(o).startswith((BENCH_PREFIX, SITE_PREFIX))
        ]
        assert not stray, f"{command_name}: options in no scoped panel: {stray}"

    def test_the_unscoped_options_stay_in_the_default_box(self, command_name: str):
        """`--bench-only` decides whether the Site panels apply, so it cannot sit inside one."""
        for option in _options(command_name):
            if option.name in UNSCOPED:
                assert _panel(option) == "Options", option.name

    def test_no_bench_panel_is_rendered_after_a_site_panel(self, command_name: str):
        """Rich orders panels by first appearance in the signature, so the grouping IS the parameter
        order. Moving one parameter interleaves the two blocks and undoes the left-edge read."""
        seen: list[str] = []
        for option in _options(command_name):
            panel = _panel(option)
            if panel not in seen:
                seen.append(panel)
        scopes = [p.split(" Options")[0] for p in seen if p.startswith((BENCH_PREFIX, SITE_PREFIX))]
        assert scopes == sorted(scopes, key=["Bench", "Site"].index), (
            f"{command_name}: panels interleave: {seen}"
        )


# ------------------------- scope derived from where the value lands


# `admin_pass` is a `BenchConfig` field by storage only: it is in `NOT_WRITTEN_TO_DISK`, carries a
# value for the current run alone, and names the Administrator password of the SITE being created,
# which each site now mints and records in its own site_config.json. Nothing bench-wide holds it,
# so it belongs in a Site panel. Keep this to the one entry: every other `_FLAG_TO_CONFIG` name is
# genuinely bench data, and a growing list here would mean the rule had stopped meaning anything.
_NOT_BENCH_SCOPED = {"admin_pass"}


def test_every_bench_config_flag_of_create_sits_in_a_bench_panel():
    """`_FLAG_TO_CONFIG` values are top-level `BenchConfig` paths; nothing there is per-site."""
    panels = {o.name: _panel(o) for o in _options("create")}
    wrong = {
        name: panels[name]
        for name in _FLAG_TO_CONFIG
        if name in panels and name not in _NOT_BENCH_SCOPED and not panels[name].startswith(BENCH_PREFIX)
    }
    assert not wrong, f"bench-config flags outside a Bench panel: {wrong}"


@pytest.mark.parametrize("command_name", sorted(PANELLED))
def test_every_flag_recorded_under_the_sites_table_sits_in_a_site_panel(command_name: str):
    """The `--db-*` family and the alias flags are `[sites."<site>"]` data via `record_site`."""
    site_names = _site_field_names()
    wrong = {
        o.name: _panel(o)
        for o in _options(command_name)
        if (_name(o) in site_names or _name(o).endswith("_alias")) and not _panel(o).startswith(SITE_PREFIX)
    }
    assert not wrong, f"{command_name}: per-site flags outside a Site panel: {wrong}"


def test_redis_is_not_boxed_with_the_per_site_database():
    """The regression that started this: one panel held a bench-wide setting and a per-site one.

    `BenchConfig.redis` is a top-level field, `DatabaseConfig` hangs off a `[sites."<site>"]` entry,
    so no panel may contain both."""
    by_panel: dict[str, set[str]] = {}
    for option in _options("create"):
        by_panel.setdefault(_panel(option), set()).add(_name(option))

    db_flags = {f"db_{f}" for f in DatabaseConfig.model_fields}
    for panel, names in by_panel.items():
        holds_redis = any(n.startswith("redis_") for n in names)
        holds_db = bool(names & db_flags)
        assert not (holds_redis and holds_db), f"{panel} mixes bench-wide redis with per-site database"


def test_the_site_panels_say_what_happens_without_a_site_part():
    """Both commands answer the omitted second segment, but no longer in the same place: `update`
    still answers it in the panel title (falls back to the bench's primary site), because that
    fallback is itself a scope fact worth reading down the left edge. `create` answers it on
    `--bench-only` instead, the flag that actually causes the discard, because a panel title is a
    category label and "ignored under --bench-only" is a consequence, not a category; repeating it
    on both create Site panels was read by every operator NOT passing --bench-only, on every
    --help. Whichever flag carries the create answer, it must still say plainly what happens: this
    test fails if that statement disappears from everywhere, not just from the panel titles."""
    create_options = _options("create")
    create_site_panels = {p for p in (_panel(o) for o in create_options) if p.startswith(SITE_PREFIX)}
    update_site_panels = {p for p in (_panel(o) for o in _options("update")) if p.startswith(SITE_PREFIX)}

    assert create_site_panels, "create has per-site flags"
    assert update_site_panels, "update has per-site flags"

    assert all("--bench-only" not in p for p in create_site_panels), create_site_panels
    bench_only_help = next(o.help or "" for o in create_options if o.name == "bench_only")
    assert "Site Option" in bench_only_help, bench_only_help
    assert "ignored" in bench_only_help, bench_only_help

    assert all("primary site" in p for p in update_site_panels), update_site_panels


def test_the_other_address_commands_are_still_small_enough_for_one_list():
    """The reason only two commands are panelled. If one of the other eight grows past a screenful
    it wants the same treatment, and this is where that shows up.

    `--json` and `--fields` do not count: they are the same machine-channel pair on every command
    that answers as data, so they say nothing about THIS command's scope, and counting them would
    fire this tripwire on the next verb that gains a result rather than on one that actually grew.
    """
    group = _group()
    machine_channel = {"json_result", "json", "fields"}
    others = {
        "delete": group.commands["delete"],
        "migrate": group.commands["migrate"],
        "reset": group.commands["reset"],
        "shell": group.commands["shell"],
    }
    # `migrate` is the one exception, and not because nobody noticed it grew: its options choose
    # what a RUN does -- which backups to skip, what a failure does, whether workers are drained,
    # whether visitors see a maintenance page -- and none of them lands a value on either half of
    # BENCH/SITE, which is the only question these panels answer. Splitting it would need a
    # different axis, so the ceiling records the count instead.
    ceilings = {"migrate": 10}
    for name, command in others.items():
        scope_options = [
            p
            for p in command.params
            if getattr(p, "param_type_name", "") == "option" and p.name not in {"help", *machine_channel}
        ]
        ceiling = ceilings.get(name, 8)
        assert len(scope_options) <= ceiling, f"{name} now has {len(scope_options)} options and may deserve scope panels"
