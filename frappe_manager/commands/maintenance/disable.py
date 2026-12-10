from datetime import UTC, datetime
from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.commands.maintenance._helpers import (
    _bench_domains,
    _extract_bench,
    _maintenance_domains,
    clear_maintenance_fragments,
    proxy_paths,
)
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.utils.callbacks import bench_site_autocompletion_callback, bench_site_callback


@example(
    "Bring the bench back",
    "{benchname}",
    benchname="mybench",
)
@example(
    "Bring one site back, leaving the bench's others in maintenance",
    "{benchname}/shop.example.com",
    benchname="mybench",
)
def disable(
    ctx: typer.Context,
    address: Annotated[
        str | None,
        typer.Argument(
            metavar="BENCH(/SITE)",
            help="Bench, or BENCH/SITE for one site's hostnames only. A bare bench name covers every domain it serves.",
            autocompletion=bench_site_autocompletion_callback,
            callback=bench_site_callback,
        ),
    ] = None,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Take the addressed domains out of maintenance and serve them again.

    A bare bench name covers every domain it serves; BENCH/SITE covers that one site's own name and its aliases, leaving the bench's other sites as they are.
    """

    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)
    benchname = address

    check_bench_migration_required(benchname)

    services, dropins, _html_host_dir, _html_container_dir = proxy_paths(ctx)

    site = ctx.obj.get("site") if ctx.obj else None
    domains, _domain_ssl, all_domains = _bench_domains(benchname, site)

    disabled = clear_maintenance_fragments(dropins, domains)

    # A domain dropped from the bench (`fm domain remove B/x`) keeps its fragment, and the loop
    # above only knows the CURRENT bench_config.toml -- so it would stay live: still listed by
    # status, and inherited (page and bypass token) by whichever bench claims that domain next.
    # Sweep those orphans, which the fragment itself names as ours.
    orphans: list[str] = []
    for domain in _maintenance_domains(dropins):
        # `all_domains`, not `domains`: with a site named, a sibling site's live fragment is not
        # an orphan, and disabling it would take a site the operator never mentioned out of
        # maintenance.
        if domain in all_domains:
            continue
        if _extract_bench(dropins.fragment_path(domain, "maintenance").read_text()) != benchname:
            continue
        dropins.remove(domain, "maintenance")
        orphans.append(domain)

    domains_cleared = [*disabled, *orphans]
    if not domains_cleared:
        if output.wants_structured_data:
            output.print_data({"domains": [], "disabled_at": None})
        return
    reloaded = services.nginx_controller.reload()
    # `disabled`/`orphans`, not `domains`: the loop skips domains with no active fragment, so
    # printing everything it was ASKED about named domains this run never touched.
    if reloaded:
        output.effect(f"Maintenance disabled for: {', '.join(domains_cleared)}")
    else:
        # reload() already warned why; the fragments are gone from disk but the proxy is still
        # running the OLD config, page included, so "disabled" here would be the same false
        # claim this command exists to avoid making.
        output.warning(
            f"Maintenance fragments cleared for: {', '.join(domains_cleared)}, but the proxy did not "
            "reload; it is still serving the maintenance page. Run 'fmx services restart nginx-proxy' "
            "to apply it."
        )
    if output.wants_structured_data:
        output.print_data({"domains": domains_cleared, "disabled_at": datetime.now(UTC).isoformat()})
