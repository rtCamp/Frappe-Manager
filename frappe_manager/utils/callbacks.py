import difflib
import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

import typer

from frappe_manager import (
    CLI_BENCH_CONFIG_FILE_NAME,
    CLI_BENCHES_DIRECTORY,
    CLI_CACHE_PATH,
    CLI_RECENT_USED_SITES_CACHE_PATH,
    DEFAULT_EXTENSIONS,
)
from frappe_manager.exceptions import AddressRefusalError, MissingArgumentError
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.site_manager.exceptions import BenchNotFoundError
from frappe_manager.utils.address import SEPARATOR, Address, parse_address
from frappe_manager.utils.helpers import get_current_fm_version
from frappe_manager.utils.process_lock import busy_operation
from frappe_manager.utils.site import (
    get_sitename_from_current_path,
    host_bench_dir,
    is_fqdn,
    is_wildcard_fqdn,
    resolve_known_name,
    validate_sitename,
)


def apps_list_validation_callback(value: list[str] | None):
    """
    Parse and validate the list of apps provided, returning AppConfig objects.

    Supports formats:
    - "erpnext" → frappe/erpnext (default org)
    - "erpnext:version-15" → frappe/erpnext:version-15
    - "frappe/erpnext:version-15" → frappe/erpnext:version-15
    - "rtcamp/custom-app:main" → rtcamp/custom-app:main
    - "frappe/frappe:version-15#apps/frappe" → subdirectory app (monorepo)

    Validation is lightweight here - actual repo existence is validated
    during cloning by AppCloner with proper error messages.

    Args:
        value (List[str] | None): The list of apps to validate.

    Raises:
        typer.BadParameter: If format is invalid or 'frappe' app is included.

    Returns:
        List[AppConfig] | None: The parsed list of apps as AppConfig objects.
    """
    from frappe_manager.site_manager.bench_config import AppConfig

    apps_list = []

    if value:
        for app in value:
            if "https://" in app or "http://" in app:
                appx = app.split(":")
                temp_appx = appx
                appx = [":".join(appx[:2])]

                if len(temp_appx) == 3 or len(temp_appx) > 3:
                    appx.append(temp_appx[2])
            # e.g. "frappe/payments:version-15#apps/payments" -- ':' = ref, '#' = subdirectory
            elif "#" in app:
                app_part = app.split("#")[0]
                appx = app_part.split(":")
                if len(appx) == 2:
                    appx = [appx[0], app.split(":", 1)[1]]
                else:
                    appx = [app]
            else:
                appx = app.split(":")

            if len(appx) > 2:
                output = get_global_output_handler()
                output.stop()
                msg = (
                    "Specify the app in the format:\n"
                    "  <appname>:<branch>\n"
                    "  <org>/<appname>:<branch>\n"
                    "  <org>/<appname>:<branch>#<subdir>\n"
                    "\nExamples:\n"
                    "  erpnext:version-15\n"
                    "  frappe/helpdesk:v1.9.1\n"
                    "  rtcamp/custom-app:main\n"
                    "  frappe/frappe:version-15#apps/frappe"
                )
                raise typer.BadParameter(msg)

            app_config = AppConfig.from_string(app)
            apps_list.append(app_config)

    return apps_list


def version_callback(version: bool | None = None):
    """
    Callback function to handle version option.

    Args:
        version (bool, optional): If True, prints the current FM version and exits. Defaults to None.
    """
    if version:
        fm_version = get_current_fm_version()
        output = get_global_output_handler()
        output.print(fm_version, emoji_code="")
        raise typer.Exit()


def _bench_names() -> list[str]:
    """Every bench fm can act on: a directory under the benches root carrying a bench config.

    The config is the test, not the directory and not the compose file, because the benches root
    also collects half-created and hand-made directories that no command could do anything with,
    and because every command reads the config before it touches a container. One registry, so
    completion, the interactive picker and `all` can never disagree about which benches exist.

    `fm list` deliberately enumerates more widely: it is a diagnostic view whose job includes
    showing a bench whose config is broken. That is a different question from this one.
    """
    try:
        entries = sorted(CLI_BENCHES_DIRECTORY.iterdir())
    except OSError:
        # No benches root yet, i.e. nothing has been created. Not an error to report from a
        # completion or a picker: there is simply nothing to offer.
        return []
    return [entry.name for entry in entries if (entry / CLI_BENCH_CONFIG_FILE_NAME).is_file()]


def resolve_bench_targets(value: str | None) -> list[str]:
    """The benches an address selects: every one for `all`, otherwise just the one named.

    One registry for every `all`, and it is the same `_bench_names` the picker and completion
    offer, so what the shell suggests is what `all` acts on.

    A directory with a compose file but an unreadable config IS included, deliberately. Excluding
    it would make `fm ssl renew all` quietly skip a bench nobody renewed and report success; the
    caller reports the failure per bench instead. That is also why this does not read any config:
    deciding membership on a file that might not parse would turn a broken bench into an absent
    one.
    """
    if value == RESERVED_BENCH_NAME:
        return _bench_names()
    return [value] if value else []


def bench_all_autocompletion_callback(incomplete: str = "") -> list[str]:
    """Shell completion for the arguments that also take `all`.

    `all` is offered alongside the bench names rather than left for the operator to remember,
    because a reserved word nothing completes reads like a word that does not exist.
    """
    return [name for name in [*_bench_names(), RESERVED_BENCH_NAME] if name.startswith(incomplete)]


def sites_autocompletion_callback(incomplete: str = "") -> list[str]:
    """Shell completion for the arguments that take a BENCH and refuse a site part.

    Bench names only. An argument whose callback rejects `BENCH/SITE` must never be offered
    one, or the shell completes the operator straight into a refusal.

    typer hands the word being completed to any completion callback that declares a `str`
    parameter for it (or one named `incomplete`), so the parameter is the whole contract; the
    default keeps the function callable in-process, where the pickers below use it.
    """
    incomplete = incomplete or ""
    return [bench for bench in _bench_names() if bench.startswith(incomplete)]


def _completable_sites(bench: str) -> list[str]:
    """The site names to offer for one bench: its own record, else what is on disk.

    This runs inside a shell completion, so it is allowed to know nothing and never allowed to
    raise: an unnamed bench, a missing bench and a bench whose config will not parse all offer
    nothing rather than putting a traceback where the operator expected a word. It also stays
    off the network and away from Docker for the same reason, which is why it reads the config
    file and the sites directory directly instead of going through `Bench`.
    """
    # Deferred: bench_config pulls in the site_manager package, which imports this module.
    from frappe_manager.site_manager.bench_config import BenchConfig

    bench_dir = CLI_BENCHES_DIRECTORY / bench
    config_path = bench_dir / CLI_BENCH_CONFIG_FILE_NAME

    if config_path.is_file():
        try:
            config = BenchConfig.import_from_toml(config_path)
            # `site_names` answers `[self.name]` for a bench that records no sites, which is a
            # bench name and not a site. Fall through to the disk instead of offering it.
            if config.sites:
                return config.site_names
        except Exception:
            pass

    return _sites_on_disk(bench_dir)


def _sites_on_disk(bench_dir: Path) -> list[str]:
    """Site directories under a bench's workspace, the fallback when the record cannot answer.

    A directory counts as a site when it holds a `site_config.json`; that is what separates the
    sites from `assets`, `apps.txt` and the rest of the bench's own furniture.
    """
    sites_dir = host_bench_dir(bench_dir) / "sites"
    try:
        entries = sorted(sites_dir.iterdir())
    except OSError:
        return []
    return [entry.name for entry in entries if (entry / "site_config.json").is_file()]


def _completable_domains(bench: str) -> list[str]:
    """Every hostname a bench serves: each site's own name, then that site's aliases.

    Wider than `_completable_sites` on purpose. A certificate is keyed by domain, so an alias is a
    valid `ssl` target and completing only site names would hide half the answers.
    """
    bench_dir = CLI_BENCHES_DIRECTORY / bench
    config_file = bench_dir / CLI_BENCH_CONFIG_FILE_NAME
    if config_file.is_file():
        try:
            from frappe_manager.site_manager.bench_config import BenchConfig

            return BenchConfig.import_from_toml(config_file).domains
        except Exception:
            # A completion is never allowed to fail loudly; fall through to the directory walk.
            pass
    return _sites_on_disk(bench_dir)


def bench_domain_autocompletion_callback(incomplete: str = "") -> list[str]:
    """Shell completion for `BENCH[/DOMAIN]`.

    Before the separator this is bench-name completion. After it the bench is named, so the offer
    becomes that bench's served hostnames, each returned as the whole word because a completion
    replaces what was typed rather than appending to it.
    """
    incomplete = incomplete or ""
    bench, separator, domain_prefix = incomplete.partition(SEPARATOR)

    if not separator:
        return sites_autocompletion_callback(incomplete)

    return [f"{bench}{SEPARATOR}{d}" for d in _completable_domains(bench) if d.startswith(domain_prefix)]


def bench_site_autocompletion_callback(incomplete: str = "") -> list[str]:
    """Shell completion for the `BENCH[/SITE]` arguments.

    Before the separator this is bench-name completion, unchanged. Once the separator is typed
    the bench is already named, so the offer switches to that bench's sites, each returned as
    the whole `BENCH/SITE` word: a completion replaces what has been typed rather than
    appending to it, so a bare site name would complete `shop/b` to `b.example.com`.
    """
    incomplete = incomplete or ""
    bench, separator, site_prefix = incomplete.partition(SEPARATOR)

    if not separator:
        return sites_autocompletion_callback(incomplete)

    return [f"{bench}{SEPARATOR}{site}" for site in _completable_sites(bench) if site.startswith(site_prefix)]


def bench_site_all_autocompletion_callback(incomplete: str = "") -> list[str]:
    """Shell completion for the `BENCH[/SITE|all]` arguments.

    `bench_site_autocompletion_callback` plus `BENCH/all`, for the same reason `all` is offered
    beside the bench names: a reserved word nothing completes reads like a word that does not
    exist. It was missing here while the interactive menu offered it, so the two surfaces
    disagreed about one entry on exactly the commands that accept it (`tools enable`,
    `apps add`).
    """
    incomplete = incomplete or ""
    bench, separator, site_prefix = incomplete.partition(SEPARATOR)

    if not separator:
        return sites_autocompletion_callback(incomplete)

    offered = [*_completable_sites(bench), RESERVED_BENCH_NAME]
    return [f"{bench}{SEPARATOR}{site}" for site in offered if site.startswith(site_prefix)]


RESERVED_BENCH_NAME = "all"
"""Refused as a bench name: a bare `all` is the address meaning every bench."""


def _did_you_mean(typed: str, known: Iterable[str], cutoff: float = 0.6) -> str | None:
    """The closest real name to `typed`, or None when nothing is close enough to be worth
    suggesting. 0.6 (difflib's own default) catches a transposition or a dropped letter
    ('shpo' -> 'shop', 'ero.localhost' -> 'erp.localhost') while staying silent on a genuinely
    unrelated name -- the two measured cases this was tuned against.

    A legacy bench directory carries the whole dotted name ('migdev.localhost'), so a typo of
    the part an operator actually types scores below the cutoff against it ('migdevv' vs
    'migdev.localhost' is 0.52, measured). Each known name is therefore also offered by its
    stem, and a stem hit suggests the real full name, never the stem.
    """
    names = list(known)
    matches = difflib.get_close_matches(typed, names, n=1, cutoff=cutoff)
    if matches:
        return matches[0]
    by_stem = {name.split(".", 1)[0]: name for name in reversed(names)}
    stem_matches = difflib.get_close_matches(typed, list(by_stem), n=1, cutoff=cutoff)
    return by_stem[stem_matches[0]] if stem_matches else None


def _commands_taking_a_site() -> list[str]:
    """Top-level `fmx` commands whose own positional admits a site part, read off the metavar
    `arguments.py` builds rather than hand-listed here -- the same technique
    `test_command_scope_panels.py` uses to keep that file's panels from drifting out of sync."""
    from typer.core import TyperGroup
    from typer.main import get_command

    from frappe_manager.commands import app

    group = get_command(app)
    if not isinstance(group, TyperGroup):
        return []
    names = []
    for name, command in group.commands.items():
        arguments = [p for p in command.params if getattr(p, "param_type_name", "") == "argument"]
        if arguments and "/SITE" in (arguments[0].metavar or ""):
            names.append(name)
    return sorted(names)


def address_refusal(
    ctx: typer.Context,
    typed: str,
    *,
    takes: str,
    known: Iterable[str] = (),
    corrected: str | None = None,
    note: str | None = None,
) -> AddressRefusalError:
    """The one place every `BENCH[/SITE]`/`BENCH[/DOMAIN]` address refusal is built, so the four
    call sites (a malformed address, a site part where only a bench is taken, a site the bench
    does not serve, `ssl add`'s bench-mode refusal) say it the same way instead of each inventing
    its own bullets.

    `takes` is the refusal's own sentence, written by the caller (it is the one thing that
    differs by call site and cannot be derived). `known` are the real names `typed` is checked
    against for a spelling suggestion. `corrected` is the REST of a replacement command line
    (just the argument, not the program name): combined with `ctx.command_path` so the suggested
    command is always the one actually invoked, never hand-typed and never stale if a command is
    renamed. `note` is one further free-form bullet.
    """
    suggestions = []
    match = _did_you_mean(typed, known)
    if match:
        suggestions.append(f"Did you mean '{match}'?")
    if corrected:
        suggestions.append(f"Did you mean: {ctx.command_path} {corrected}")
    if note:
        suggestions.append(note)
    return AddressRefusalError(takes, suggestions=suggestions)


def _parse_or_refuse(ctx: typer.Context, value: str) -> Address:
    """Parse an address, turning a parse failure into the CLI's own refusal.

    `parse_address` is pure and raises `ValueError`; the CLI layer owns how a refusal
    reaches the operator, so it becomes an `AddressRefusalError` here and nowhere deeper.
    """
    try:
        return parse_address(value)
    except ValueError as e:
        raise address_refusal(ctx, value, takes=str(e)) from e


def _pick_bench_name() -> str | None:
    """The bench menu, in the one place its prompt and options are written.

    None when there is no bench to offer. Exceptions PROPAGATE, because the two callers disagree
    about what an unanswerable prompt means and both are right: a parameter callback turns it into
    a `MissingArgumentError` naming the argument to pass, while a command body that has other modes
    to fall back on treats it as "no answer" and reports the address itself.
    """
    names = _bench_names()
    if not names:
        return None

    output = get_global_output_handler()

    # Said BEFORE the menu blocks, because this line is the only thing a hung job leaves in its
    # log. A pty with nobody typing cannot be told apart from a human reading the menu, so fm can
    # still end up waiting here; when it does, the log names the two ways out instead of showing a
    # menu nobody can answer.
    output.print("No bench name given. Pass one as an argument, or -n to refuse the prompt.", emoji_code="")

    # Busy benches are LABELLED, not hidden: the menu used to offer a bench and the command
    # would then refuse it ("Bench ztest is busy: create (pid 19176) is running on it"), with
    # nothing on screen to explain the choice was never going to work. Still selectable, because
    # the create it is waiting on can finish while the menu is on screen, and because the lock
    # is the only honest authority on this -- the label is a hint, the flock decides.
    labels: dict[str, str] = {}
    for name in get_sorted_sites_list(names):
        operation = busy_operation(name)
        labels[f"{name}  (busy: {operation})" if operation else name] = name

    selected = output.prompt_fuzzy(
        prompt="Select bench (↑↓ navigate, type to search)",
        choices=list(labels),
        vi_mode=True,
        mandatory=True,
        qmark="🤔",
        amark="🤔",
    )

    selected = labels.get(selected, selected)
    if selected:
        update_sites_cache(selected)

    return selected


def _resolve_bench(sitename: str | None) -> str:
    """A bench name: the CWD fallback, then the picker, then normalise and require it exists."""
    if not sitename:
        sitename = get_sitename_from_current_path()

    if not sitename:
        try:
            sitename = _pick_bench_name()
        except Exception as e:
            raise MissingArgumentError(
                "Bench name is required in non-interactive mode",
                suggestions=[
                    "Specify the bench name as a positional argument",
                    "Run 'fmx list' to see available benches",
                ],
            ) from e

    if sitename is None:
        # `_pick_bench_name` returns None only when there is no bench to offer, so this is a bare
        # host, not a bad value. It used to raise "Invalid selection. Must match existing sites",
        # which names a selection the operator never made and sites they were never shown.
        raise MissingArgumentError(
            "No benches exist yet on this host",
            suggestions=["Create one with 'fmx create <name>'"],
        )

    # A bench name is a name, not a domain: it is taken as typed. `validate_sitename` still runs,
    # because the name has to be a legal DNS label to serve as a directory and a compose prefix,
    # but its `.localhost` form is only used as the LEGACY fallback below.
    fqdn = validate_sitename(sitename)

    bench_path = CLI_BENCHES_DIRECTORY / sitename

    if not bench_path.exists():
        # Benches created before the names came apart are named `shop.localhost`, so `fm start shop`
        # has to keep finding one. Tried second, so a bench genuinely called `shop` always wins and
        # the fallback can never shadow it.
        legacy_path = CLI_BENCHES_DIRECTORY / fqdn
        if legacy_path != bench_path and legacy_path.exists():
            return fqdn
        not_found = BenchNotFoundError(sitename, bench_path)
        match = _did_you_mean(sitename, _bench_names())
        if match:
            not_found.suggestions.insert(0, f"Did you mean '{match}'?")
        raise not_found

    return sitename


def sitename_callback(ctx: typer.Context, sitename: str | None):
    """`BENCH` for every command that acts on a whole bench.

    An address carrying a site part is refused rather than ignored: containers, the
    workspace and the workers are shared by every site in a bench, so there is no
    per-site meaning to invent for these commands.
    """
    if sitename:
        address = _parse_or_refuse(ctx, sitename)
        if address.site is not None:
            site_commands = _commands_taking_a_site()
            raise address_refusal(
                ctx,
                sitename,
                takes=f"{ctx.info_name} takes a bench, not a site.",
                corrected=address.bench,
                note=(
                    "Commands that take a site: " + ", ".join(f"fmx {c}" for c in site_commands)
                    if site_commands
                    else None
                ),
            )
        sitename = address.bench

    return _resolve_bench(sitename)


def bench_all_callback(ctx: typer.Context, sitename: str | None):
    """`BENCH` or `all` for the commands that can act on every bench in one run.

    `all` short-circuits the must-exist resolution below it: it is an address, not a name, so
    there is no directory to find. Everything else is `sitename_callback` exactly, including the
    refusal of a site part, because acting on every bench is still a bench-scoped act.
    """
    if sitename == RESERVED_BENCH_NAME:
        return sitename

    return sitename_callback(ctx, sitename)


def _recorded_sites(bench: str) -> list[str]:
    """The sites a bench serves, from its `[sites]` table.

    Falls back to `[bench]` when the config is absent, unreadable or records nothing. That is not a
    compatibility branch for an old shape: this runs in a parameter callback, so it must not be the
    thing that turns a broken config into a stack trace before the command body gets a chance to
    report it properly. A bench whose config cannot be read will fail again, and better, in the body.
    """
    # Deferred: bench_config pulls in the site_manager package, which imports this module.
    from frappe_manager.site_manager.bench_config import BenchConfig

    config_path = CLI_BENCHES_DIRECTORY / bench / CLI_BENCH_CONFIG_FILE_NAME
    if not config_path.is_file():
        return [bench]
    try:
        recorded = BenchConfig.import_from_toml(config_path).sites
    except Exception:
        return [bench]
    return list(recorded) if recorded else [bench]


def _unfinished_create(bench: str) -> str | None:
    """The site an interrupted `fmx create` left half-made (`[site_creation]`), or None.

    Same read-tolerance as `_recorded_sites`: a config that is absent or will not load must not
    turn this callback into a stack trace.
    """
    from frappe_manager.site_manager.bench_config import BenchConfig

    config_path = CLI_BENCHES_DIRECTORY / bench / CLI_BENCH_CONFIG_FILE_NAME
    if not config_path.is_file():
        return None
    try:
        marker = BenchConfig.import_from_toml(config_path).site_creation
    except Exception:
        return None
    return marker.site if marker else None


def _alias_owner(bench: str, name: str) -> str | None:
    """The site recording `name` as one of its aliases, or None.

    An alias is another hostname for a site, so it is a name an operator may reasonably type when
    they mean the site: on a bench whose site is `b.example.com` and whose alias is
    `www.b.example.com`, either is what you remember. These commands act on a SITE, so the address
    has to name one, and refusing with the canonical name makes that a lesson rather than a dead
    end.

    Silent on a config that will not load, like :func:`_recorded_sites` above and for the same
    reason: a parameter callback must not turn a broken config into a stack trace before the body
    can report it properly.
    """
    # Deferred: bench_config pulls in the site_manager package, which imports this module.
    from frappe_manager.site_manager.bench_config import BenchConfig

    config_path = CLI_BENCHES_DIRECTORY / bench / CLI_BENCH_CONFIG_FILE_NAME
    if not config_path.is_file():
        return None
    try:
        sites = BenchConfig.import_from_toml(config_path).sites or {}
    except Exception:
        return None
    for site_name, entry in sites.items():
        if name in (getattr(entry, "alias_domains", None) or []):
            return str(site_name)
    return None


def _pick_site_part(bench: str, *, allow_all: bool, allow_bare: bool) -> str | None:
    """The site half of a `BENCH/SITE` address, picked from what the bench records.

    The menu follows the ADDRESS the command accepts, which is the rule `ssl add` already works
    by: a command whose metavar reads `BENCH(/SITE)` can act on one named site, so answering
    that half on the operator's behalf is inference -- on a three-site bench a bare address
    silently meant the first one. A command taking a bare `BENCH` never reaches here.

    `allow_bare` offers the bench itself as an entry, because for several of these commands a
    bare address is not "the first site" but a bench-WIDE act: `fmx auth status shop` answers
    "not configured; bench defaults apply" rather than naming a site (measured). Dropping that
    entry would remove a reachable meaning.

    None when there is nothing to choose between -- one site, no `all`, no bench-wide meaning --
    so a single-site bench still answers in one keystroke.
    """
    recorded = _recorded_sites(bench)
    choices = ([bench] if allow_bare else []) + [f"{bench}/{site}" for site in recorded]
    if allow_all:
        choices.append(f"{bench}/{RESERVED_BENCH_NAME}")
    if len(choices) < 2:
        return None

    selected = get_global_output_handler().prompt_fuzzy(
        prompt="Select address (↑↓ navigate, type to search)",
        choices=choices,
        vi_mode=True,
        mandatory=True,
        qmark="🤔",
        amark="🤔",
    )
    # A bench name never contains `/`, so its absence is the bench-wide entry.
    if not selected or "/" not in selected:
        return None
    return selected.split("/", 1)[1]

def _resolve_bench_site(ctx: typer.Context, value: str | None, *, allow_all: bool) -> str | None:
    """`BENCH[/SITE]`, returning the BENCH and stashing the site half on `ctx.obj["site"]`.

    Returns the BENCH name, exactly as `sitename_callback` does, so command bodies keep
    receiving a plain bench-directory name and the 21 `Bench.get_object` call sites are
    untouched. A named site rides on `ctx.obj["site"]` instead.

    `allow_all` decides whether the reserved word `all` is a legal site half. It is off for the
    commands that address exactly one site, so `fm delete shop/all` and `fm reset shop/all` are
    refused by the PARSER rather than by a check each body has to remember: a missed check there
    would drop or reinstall every schema on the bench.
    """
    site = None
    picked = False

    if value:
        address = _parse_or_refuse(ctx, value)
        value = address.bench
        site = address.site
    else:
        # Only a menu answer leads to a second menu. A bench implied by the CWD was not asked
        # for either, but the operator stood in it deliberately, and prompting there would put a
        # question in front of every bare command run inside a bench directory.
        picked = not get_sitename_from_current_path()

    bench = _resolve_bench(value)

    if site is None and picked:
        try:
            site = _pick_site_part(bench, allow_all=allow_all, allow_bare=True)
        except Exception:
            # The bench is already answered; an unanswerable second menu falls back to the bare
            # address, which is what this command did before the menu existed.
            site = None

    if site is not None:
        if allow_all and site == RESERVED_BENCH_NAME:
            # Carried through unresolved: the body fans out over `bench_config.site_names`, which is
            # the only place that knows what "all" means at the time it acts.
            if ctx.obj is not None:
                ctx.obj["site"] = RESERVED_BENCH_NAME
            return bench

        recorded = _recorded_sites(bench)
        typed = site
        site = resolve_known_name(site, recorded) or validate_sitename(site)
        if site not in recorded:
            # An alias is a hostname OF a site, so it is a name worth recognising rather than just
            # rejecting. Checked against what was TYPED, not the `.localhost` form: normalising
            # first would turn a bare-label alias into a name no config records and lose the match.
            owner = _alias_owner(bench, typed)
            if owner:
                raise address_refusal(
                    ctx,
                    typed,
                    takes=(
                        f"bench '{bench}' has no site '{typed}'. It is an alias of '{owner}', "
                        f"which is the site these commands act on."
                    ),
                    corrected=f"{bench}/{owner}",
                )
            if typed == RESERVED_BENCH_NAME and not allow_all:
                # `validate_sitename` already turned the typed 'all' into 'all.localhost' above,
                # so a refusal built from `site` quotes a suffix the operator never wrote. Quote
                # what was TYPED, and name both real next steps: one site, or the whole bench.
                example_site = sorted(recorded)[0]
                raise address_refusal(
                    ctx,
                    typed,
                    takes=(
                        f"bench '{bench}' has no site '{typed}': "
                        f"'{RESERVED_BENCH_NAME}' means every site, which {ctx.info_name} does not accept."
                    ),
                    corrected=f"{bench}/{example_site}",
                    note=f"Delete the whole bench instead: fmx delete {bench}"
                    if ctx.info_name == "delete"
                    else f"Act on the whole bench instead: fmx {ctx.info_name} {bench}",
                )
            known_sites = ", ".join(f"'{s}'" for s in sorted(recorded))
            raise address_refusal(
                ctx,
                typed,
                takes=f"bench '{bench}' has no site '{site}'. It serves {known_sites}.",
                known=recorded,
                note=f"Use '{bench}/all' for every site" if allow_all else None,
            )
        # `ctx.obj` is None under --help, which short-circuits before app_callback fills it.
        if ctx.obj is not None:
            ctx.obj["site"] = site

    return bench


def bench_site_callback(ctx: typer.Context, value: str | None) -> str | None:
    """`BENCH[/SITE]` for the commands that act on exactly one site.

    `ctx` must be annotated: typer matches the context parameter by annotation and then
    takes the last un-annotated parameter as the value.
    """
    return _resolve_bench_site(ctx, value, allow_all=False)


def bench_site_all_callback(ctx: typer.Context, value: str | None) -> str | None:
    """`BENCH[/SITE|all]` for a command whose per-site work can fan out over the whole bench."""
    return _resolve_bench_site(ctx, value, allow_all=True)


def bench_domain_callback(ctx: typer.Context, value: str | None) -> str | None:
    """`BENCH[/DOMAIN]` for the `ssl` commands, where the second segment is a served HOSTNAME.

    A different second segment from `bench_site_callback`, and deliberately so. That one validates
    against `site_names`; a certificate is keyed by DOMAIN (`SSLCertificate.domain`), and a bench
    serves its sites' names AND their aliases. Every site name is a served domain, so the two agree
    wherever they overlap; this one additionally admits an alias, which is meaningful for a
    certificate and meaningless for a schema.

    Returns the bench UNCHANGED: no normalisation and no must-exist check, because these commands
    also manage domains belonging to no bench at all (`--standalone`), and in that mode this
    argument carries the external domain itself.

    The domain is NOT checked against the bench here. `bench_helpers` already does that with the
    bench loaded, and its refusal names the allowed domains and how to add one; doing it here would
    mean loading the config twice to say the same thing worse.
    """
    if not value:
        return value

    address = _parse_or_refuse(ctx, value)

    if address.site is not None and ctx.obj is not None:
        ctx.obj["domain"] = address.site

    return address.bench


def bench_served_domain_callback(ctx: typer.Context, value: str | None) -> str | None:
    """`BENCH[/DOMAIN]` where the bench MUST exist, unlike :func:`bench_domain_callback`.

    The `ssl` commands can take a domain belonging to no bench at all under `--standalone`, which is
    why their callback resolves nothing and checks nothing. A command with no such mode still wants
    what every bench argument gives: the CWD fallback, the picker when the name is omitted, the
    legacy `<name>.localhost` directory form, and a refusal naming the bench that is missing.

    The DOMAIN half is stashed unvalidated, on the same `ctx.obj["domain"]` key the ssl commands
    use. Checking it here would mean loading the bench config twice to say the same thing worse: the
    body has the bench in hand and can name the domains it serves.
    """
    domain = None

    if value:
        address = _parse_or_refuse(ctx, value)
        value = address.bench
        domain = address.site

    bench = _resolve_bench(value)

    if domain is not None and ctx.obj is not None:
        ctx.obj["domain"] = domain

    return bench


def get_cache_file() -> Path:
    """Returns the path to the cache file for recently used sites"""
    CLI_CACHE_PATH.mkdir(parents=True, exist_ok=True)
    return CLI_RECENT_USED_SITES_CACHE_PATH


def update_sites_cache(sitename: str) -> None:
    """Updates the cache with the most recently used site"""
    cache_file = get_cache_file()
    try:
        if cache_file.exists():
            with open(cache_file) as f:
                cache = json.load(f)
        else:
            cache = {"sites": []}

        cache["sites"] = [s for s in cache["sites"] if s["name"] != sitename]
        cache["sites"].insert(0, {"name": sitename, "last_used": datetime.now().isoformat()})

        cache["sites"] = cache["sites"][:10]

        with open(cache_file, "w") as f:
            json.dump(cache, f)
    except Exception:
        pass


def get_sorted_sites_list(sites_list: list[str]) -> list[str]:
    """Returns sites list with recently used sites first, but only for sites that actually exist"""
    cache_file = get_cache_file()
    try:
        if cache_file.exists():
            with open(cache_file) as f:
                cache = json.load(f)

            cached_sites = [s["name"] for s in cache["sites"] if s["name"] in sites_list]

            remaining_sites = [s for s in sites_list if s not in cached_sites]

            return cached_sites + remaining_sites
    except Exception:
        pass

    return sites_list


def prompt_for_bench_selection(current_value: str | None) -> str | None:
    """The bench menu for a command body rather than a parameter callback.

    The `ssl` subcommands cannot resolve their bench in the callback, because `--standalone` gives
    the same argument an external domain that belongs to no bench, so the refusal has to wait until
    the body knows which mode it is in. An unanswerable prompt is None here and the caller reports
    the address; :func:`_resolve_bench` raises instead.
    """
    if current_value:
        return current_value

    benchname = get_sitename_from_current_path()
    if benchname:
        return benchname

    try:
        return _pick_bench_name()
    except Exception:
        # No terminal to ask on. The caller's own error names the address it wanted.
        return None


def code_command_extensions_callback(extensions: list[str]) -> list[str]:
    extx = extensions + DEFAULT_EXTENSIONS
    unique_ext: set = set(extx)
    unique_ext_list: list[str] = [x for x in unique_ext]
    return unique_ext_list


def create_command_sitename_callback(ctx: typer.Context, sitename: str):
    """`BENCH` to create a bench, or `BENCH/SITE` to add a site to one that exists.

    The site half rides on `ctx.obj["site"]`, the same channel `bench_site_callback` uses, so the
    command body keeps receiving a bench name and nothing downstream has to learn a new type.
    """
    address = _parse_or_refuse(ctx, sitename)

    if address.bench == RESERVED_BENCH_NAME:
        # Checked before validate_sitename, which would turn it into `all.localhost`.
        raise typer.BadParameter(
            f"'{RESERVED_BENCH_NAME}' is reserved as an address meaning every bench, so it cannot be a bench name"
        )

    if address.site is not None:
        _ = validate_sitename(address.bench)
        site = validate_sitename(address.site)

        # A missing bench is not an error here: `fm create shop/erp.localhost` builds `shop` with
        # `erp.localhost` as its first site, which is also the only way to give a bench a first
        # site named differently from the bench. The site rides on `ctx.obj` either way; the body
        # branches on whether the bench was already there.
        try:
            bench = _resolve_bench(address.bench)
        except BenchNotFoundError:
            # `--help` short-circuits before app_callback fills ctx.obj, so there is nothing to
            # carry the site on and nothing downstream to act. Keep the original refusal.
            if ctx.obj is None:
                raise
            ctx.obj["first_site"] = site
            return address.bench

        recorded = _recorded_sites(bench)
        unfinished = _unfinished_create(bench)
        if unfinished is not None:
            # Checked before the `site in recorded` branch below, and regardless of whether `site`
            # is the half-made one or a third name entirely: a SECOND create -- for the same site
            # or a different one -- would overwrite this marker with its own before the first is
            # ever cleaned up, losing the only record of what `new-site` actually touched.
            raise typer.BadParameter(
                f"Creating {unfinished} on {bench} was interrupted, so the site is half made\n"
                f"  Remove it:  fmx delete {bench}/{unfinished}\n"
                f"  Then rerun: fmx create {bench}/{unfinished}"
            )
        if site in recorded:
            raise typer.BadParameter(
                f"bench '{bench}' already serves the site '{site}'. It serves "
                f"{', '.join(repr(s) for s in sorted(recorded))}."
            )

        # `ctx.obj` is None under --help, which short-circuits before app_callback fills it.
        if ctx.obj is not None:
            ctx.obj["site"] = site
        return bench

    # Validate the name WITHOUT taking the `.localhost` form it returns. A bench name is just a
    # name from here on: `fm create shop` makes a bench called `shop`, and the site it serves is
    # `shop.localhost`, minted from this same name inside the command. `validate_sitename` is still
    # the right validator, because a bench name has to be a legal DNS label either way: it becomes
    # a directory name and a compose project prefix.
    _ = validate_sitename(address.bench)
    benchname = address.bench

    bench_path = CLI_BENCHES_DIRECTORY / benchname

    if bench_path.exists():
        raise typer.BadParameter(f"The bench '{benchname}' already exists at {bench_path}. Aborting operation.")

    # A bench created before the names came apart is named `shop.localhost`, so `fm create shop`
    # would otherwise happily make a second bench beside it serving the same site.
    legacy_path = CLI_BENCHES_DIRECTORY / validate_sitename(address.bench)
    if legacy_path != bench_path and legacy_path.exists():
        raise typer.BadParameter(
            f"The bench '{legacy_path.name}' already exists at {legacy_path} and serves the site "
            f"'{legacy_path.name}', which is the site '{benchname}' would serve. Aborting operation."
        )

    return benchname


def alias_domains_validation_callback(value: "str | list[str] | None") -> list[str]:
    """Validate `--alias-domains`, given once, several times, or comma-separated in each.

    The metavar is `DOMAIN...`, which in fmx's catalogue means repeatable, so a second
    occurrence has to ADD rather than replace. It did neither: typer handed the last value
    through and the earlier domains vanished with nothing said, so a bench created with two
    `--alias-domains` flags served one of them. Measured.
    """
    if not value:
        return []

    raw = [value] if isinstance(value, str) else list(value)
    domains = [domain.strip() for part in raw for domain in part.split(",") if domain.strip()]

    if not domains:
        return []

    validated_domains = []

    for domain in domains:
        if domain.startswith("*."):
            if not is_wildcard_fqdn(domain):
                output = get_global_output_handler()
                output.stop()
                raise typer.BadParameter(
                    f"Invalid wildcard domain '{domain}'. Wildcard domains must be in format '*.example.com'.",
                )
            validated_domains.append(domain)
        else:
            if not is_fqdn(domain):
                output = get_global_output_handler()
                output.stop()
                raise typer.BadParameter(
                    f"Invalid domain '{domain}'. Domain must be a valid FQDN (e.g., 'www.example.com').",
                )
            if "." not in domain:
                output = get_global_output_handler()
                output.stop()
                raise typer.BadParameter(f"Invalid domain '{domain}'. Domain must include a TLD (e.g., 'example.com').")
            validated_domains.append(domain)

    if len(validated_domains) != len(set(validated_domains)):
        output = get_global_output_handler()
        output.stop()
        raise typer.BadParameter("Duplicate domains found in alias domains list.")

    return validated_domains
