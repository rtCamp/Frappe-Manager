"""Shared `Annotated` aliases for the bench/site/domain positional argument.

Most `fm` commands take the same positional address, and the declaration --
help text, shell completion, and the `sitename_callback` validator that also
normalises a bare name to `<name>.localhost` -- used to be copy-pasted into
every command module. These aliases are that one declaration, so a change to the
help text or a validator lands on every command at once instead of drifting.

There are NINE aliases, grouped below by the address grammar they accept.
That grammar is what `fm --help` groups commands by, in the `_PANEL_BENCH`,
`_PANEL_SITE` and `_PANEL_DOMAIN` constants at
`frappe_manager/commands/__init__.py:247-250`: a command whose alias accepts
no site or domain part sits in "Bench commands", one whose alias's metavar
carries `/SITE` sits in "Site commands", one whose metavar carries `/DOMAIN`
sits in "Domain commands". This docstring and that panel grouping describe
the same taxonomy; keep them in step.

Bench only, no site or domain part is ever accepted:

* :data:`BenchNameArgument` -- optional, validated. The default for a command
  that operates on an existing bench: omitting the name falls back to the bench
  in the current directory and, failing that, `sitename_callback` opens an
  interactive picker. An address carrying a site part is REFUSED, because these
  commands act on the whole bench.

* :data:`RequiredBenchNameArgument` -- same help text and same validator, but
  REQUIRED. Used by `fm prune` and `fm switch`. This is the trap: because the
  help text is identical, the two look like duplicates of the optional alias and
  they are not. Making them optional hands a bench-less invocation to
  `sitename_callback`'s interactive picker, i.e. `fm prune` with no arguments
  would silently offer to prune whatever bench the picker lands on instead of
  refusing. Do not collapse these two aliases into one.

* :data:`BenchAllArgument` -- a bench name or the `all` address, for `fm migrate`,
  the one bench-scoped command that can run over every bench at once. `all` is a
  reserved word refused as a bench NAME at create time, which is what lets it mean
  something else in this position without ambiguity.

Bench, optionally with a SITE part:

* :data:`BenchSiteArgument` -- optional, validated, and the ONLY alias that
  accepts a site part. Four commands use it, for three different reasons.
  `fm shell` addresses a site because `FRAPPE_SITE` in the container makes bare
  `bench` commands inside the shell target it. `fm delete` and `fm reset`
  address one because a bench holds several sites now, and destroying one site
  is not destroying the bench. `fm update` carries it for `--db-ca`, its one
  remaining Site Option. The bench name is what reaches the command body,
  exactly as with the other aliases; the site rides on `ctx.obj["site"]`.
  It is also the only alias whose shell completion offers sites: the others carry
  `sites_autocompletion_callback`, which completes bench names alone, so an
  argument that refuses a site part can never complete the operator into one.

* :data:`BenchSiteAllArgument` -- the same address as :data:`BenchSiteArgument`,
  plus `BENCH/all`. `fm apps add` and `fm tools enable`/`fm tools disable` use it,
  because installing an app or toggling the admin-tools route is per-site work
  that legitimately fans out.

Bench, optionally with a served DOMAIN part. The `fm ssl` subcommands use these:
a certificate is keyed by hostname rather than site, so a bench's aliases are
addressable here and are not in :data:`BenchSiteArgument`:

* :data:`BenchDomainArgument` -- optional, and deliberately WITHOUT the must-exist
  check, for `fm ssl add` and `fm ssl remove`. They also manage certificates for
  domains that belong to no bench, so `sitename_callback`'s must-exist check would
  reject valid input; they resolve the bench themselves. It does no must-exist
  check because `--standalone` puts an external domain in this same position.

* :data:`BenchServedDomainArgument` -- the same second segment as
  :data:`BenchDomainArgument`, but the bench must EXIST. `fm ngrok` uses it: the
  tunnel rewrites the `Host:` header, and a host can be an alias, so the
  population is domains rather than sites, but there is no standalone mode here
  to exempt from the must-exist check.

* :data:`BenchDomainAllArgument` -- the same address as :data:`BenchDomainArgument`,
  plus a bare `all`, for `fm ssl renew`, the one `ssl` command that legitimately
  acts across every bench and domain at once.

* :data:`BenchOnlyAllArgument` -- `BENCH|all` for `fm ssl list`, which reports per
  BENCH and refuses a domain part outright: naming one would narrow a listing
  command, not target an action.

Commands whose address argument genuinely differs (`create`, `compose`, `bake`,
`maintenance`, `auth`, `ssl dns-config cloudflare`) keep their own inline
declaration on purpose and must NOT be moved here.
"""

from typing import Annotated

import typer

from frappe_manager.utils.callbacks import (
    bench_all_autocompletion_callback,
    bench_all_callback,
    bench_domain_autocompletion_callback,
    bench_domain_callback,
    bench_served_domain_callback,
    bench_site_all_autocompletion_callback,
    bench_site_all_callback,
    bench_site_autocompletion_callback,
    bench_site_callback,
    sitename_callback,
    sites_autocompletion_callback,
)

# Metavars use `BENCH(/SITE)` rather than the conventional `BENCH[/SITE]`, and not by preference.
# Rich reads `[/SITE]` as a CLOSING markup tag and raises MarkupError, which takes down any path
# that prints a usage line through fm's output handler. `[SITE]` without the slash survives but
# reads as a second argument rather than an optional suffix, so parentheses carry the optionality
# and the slash carries the grammar. See tests/unit/output_manager/test_markup_escaping.py.
BenchNameArgument = Annotated[
    str | None,
    typer.Argument(
        metavar="BENCH",
        help="Bench to act on. Omit to pick from the benches you have.",
        autocompletion=sites_autocompletion_callback,
        callback=sitename_callback,
    ),
]
"""Optional, validated bench name. Call sites keep their `= None` default."""

BenchAllArgument = Annotated[
    str | None,
    typer.Argument(
        metavar="BENCH|all",
        help="Bench to act on, or 'all' for every bench fmx manages. Omit to pick from the benches you have.",
        autocompletion=bench_all_autocompletion_callback,
        callback=bench_all_callback,
    ),
]
"""Bench name or the `all` address, for the commands that can run over every bench at once."""

RequiredBenchNameArgument = Annotated[
    str,
    typer.Argument(
        metavar="BENCH",
        help="Bench to act on.",
        autocompletion=sites_autocompletion_callback,
        callback=sitename_callback,
    ),
]
"""Validated bench name that must be given explicitly. Declared with no default."""

BenchSiteArgument = Annotated[
    str | None,
    typer.Argument(
        metavar="BENCH(/SITE)",
        help="Bench, or BENCH/SITE to act on one of its sites. Without a site part, the bench's primary site is used.",
        autocompletion=bench_site_autocompletion_callback,
        callback=bench_site_callback,
    ),
]
"""Optional address. The only alias that accepts a site part; `fmx shell`, `fmx delete`, `fmx reset` and `fmx update` use it."""

BenchSiteAllArgument = Annotated[
    str | None,
    typer.Argument(
        metavar="BENCH(/SITE|all)",
        help="Bench, BENCH/SITE for one of its sites, or BENCH/all for every site it serves.",
        autocompletion=bench_site_all_autocompletion_callback,
        callback=bench_site_all_callback,
    ),
]
"""The same address as :data:`BenchSiteArgument`, plus `BENCH/all`.

A separate alias AND a separate callback, unlike the domain pair below. The domain callback does no
must-exist check, so `all` passes through it for free and each body decides; the site callback does
check, so `all` needs explicit permission. Granting it in the shared callback would have made
`fmx delete shop/all` and `fmx reset shop/all` parse, and a body that forgot to refuse would drop or
reinstall every schema on the bench. `fmx apps add` and `fmx tools enable`/`fmx tools disable` use this:
installing an app or toggling the admin-tools route is per-site work that legitimately fans out over
every site the bench serves."""

BenchDomainArgument = Annotated[
    str | None,
    typer.Argument(
        metavar="BENCH(/DOMAIN)",
        help="Bench, or BENCH/DOMAIN to act on one hostname it serves. 'BENCH/all' means every domain of that bench; a bare domain is for --standalone.",
        autocompletion=bench_domain_autocompletion_callback,
        callback=bench_domain_callback,
    ),
]
"""Optional address whose second segment is a served DOMAIN, not a site.

The `ssl` commands use it: a certificate is keyed by domain, and a bench serves its sites' names
AND their aliases, so the population is wider than `BenchSiteArgument`'s. It does no must-exist
check, because `--standalone` puts an external domain in this same position."""

BenchServedDomainArgument = Annotated[
    str | None,
    typer.Argument(
        metavar="BENCH(/DOMAIN)",
        help="Bench, or BENCH/DOMAIN to reach one hostname it serves. Without a domain part, the bench's primary site is used.",
        autocompletion=bench_domain_autocompletion_callback,
        callback=bench_served_domain_callback,
    ),
]
"""The same second segment as :data:`BenchDomainArgument`, but the bench must EXIST.

Same metavar, different callback. The `ssl` commands accept a domain belonging to no bench under
`--standalone`, so theirs cannot require one; a command without that mode keeps the CWD fallback,
the picker and the missing-bench refusal that every other bench argument has. `fmx ngrok` uses it:
the tunnel rewrites the `Host:` header, and a host can be an alias, so the population is domains
rather than sites."""

BenchDomainAllArgument = Annotated[
    str | None,
    typer.Argument(
        metavar="BENCH(/DOMAIN)|all",
        help="Bench, BENCH/DOMAIN for one hostname, 'BENCH/all' for every domain of that bench, or 'all' for every bench. A bare domain is for --standalone.",
        autocompletion=bench_domain_autocompletion_callback,
        callback=bench_domain_callback,
    ),
]
"""The same address as :data:`BenchDomainArgument`, for the `ssl` commands that also accept a bare
`all`.

Same callback and same completion: the difference is only which forms the command will act on, and
that is enforced in each body. It is a separate alias so the USAGE LINE cannot claim a form the
command refuses. `fmx ssl add all` and `fmx ssl remove all` are refused (a certificate per domain of
every bench crosses Let's Encrypt's rate limit, and dropping every certificate is a fleet-wide move
to plain HTTP), while `fmx ssl renew all` is the whole point of having it."""

BenchOnlyAllArgument = Annotated[
    str | None,
    typer.Argument(
        metavar="BENCH|all",
        help="Bench, or 'all' for every bench and the external domains together. Required: there is no default bench to fall back on. Naming a single domain is refused: this reports every certificate the bench holds.",
        autocompletion=bench_domain_autocompletion_callback,
        callback=bench_domain_callback,
    ),
]
"""`BENCH|all` for `fmx ssl list`, which reports per BENCH and refuses a domain part.

Carries the domain callback so a slashed value is still parsed and reported by the command rather
than dying in the parser, but the metavar does not offer a form the command will not act on."""


JsonResultOption = Annotated[
    bool,
    typer.Option("--json", help="Emit this command's result as JSON on clean stdout."),
]
"""A command's own `--json`: its RESULT, one document, on stdout.

Not `fmx --events json`, which replaces rendering everywhere with an event stream. Both spelled
`--json` made one token's POSITION decide which of two unrelated things you got. This one sits on
the command, so `fmx info mybench --json` parses; prose already goes to stderr, so stdout is
parseable without suppressing anything."""


JsonFieldsOption = Annotated[
    list[str] | None,
    typer.Option(
        "--fields",
        metavar="FIELD...",
        help="Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.",
    ),
]
"""Sits on the command beside its `--json`, because a flag that trims that flag's output and
cannot be typed next to it is a flag nobody finds. An unknown key is ignored rather than
refused: a caller naming a key this version does not emit wants the rest of its answer."""


def _apply_fields(fields: "str | list[str] | None") -> None:
    """Trim a `--json` result to the named keys. One parser for twelve commands, so the spelling
    cannot drift between them.

    `FIELD...` means repeatable in fmx's catalogue, so a second `--fields` ADDS. It used to
    replace, silently, the same way `--alias-domains` did.
    """
    from frappe_manager.output_manager import get_global_output_handler

    raw = [fields] if isinstance(fields, str) else list(fields or [])
    keys = [key.strip() for part in raw for key in part.split(",") if key.strip()]
    get_global_output_handler().set_result_fields(keys if fields else None)
