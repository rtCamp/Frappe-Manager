"""Drain-and-maintenance guard shared by `fmx migrate` and `fmx services migrate` (B133).

Neither migration tier used to suspend a bench's RQ workers or raise fmx's own maintenance page
before the tier's own work could stop or recreate that bench's containers: a worker kept pulling
jobs right up to the moment its container died, and a visitor saw whatever the bench happened to
be serving mid-cutover rather than a page saying so. This wraps the whole migration run so every
bench it is about to touch is quiesced first, using the exact drain gate `fmx switch`/`fmx
restart` already use (`worker_drain.rq_suspended`) and the exact fragment `fmx maintenance enable`
already writes (`write_maintenance_fragments`) -- never a second implementation of either.
"""

from __future__ import annotations

import secrets
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING

from frappe_manager import BENCHES_DIRNAME, CLI_BENCHES_DIRECTORY, CLI_DIR, CLI_LEGACY_BENCHES_DIRECTORY
from frappe_manager.migration_manager.migration_helpers import MigrationBench
from frappe_manager.site_manager.modules.worker_drain import rq_suspended

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from frappe_manager.output_manager import OutputHandler


def _bench_is_running(name: str, benches_dir: Path, output: OutputHandler) -> bool | None:
    """A bench whose directory is genuinely gone reads as not-running with no exception at all:
    `ComposeFile` and the docker status read both tolerate a missing file and return False cleanly
    -- the same tolerance `_bench_domains` documents for reading a broken bench's domains.
    Everything that DOES reach the except below is therefore a status fmx could not read, not one
    it read as down: a corrupt compose file, a permissions error, docker itself refusing. Returns
    None rather than collapsing into True/False, because "unreadable" must stay guarded at BOTH
    ends of a migration and those are opposite booleans: the entry check below must NOT skip it
    (unlike a confirmed-False), and the exit check must NOT lower its page (unlike a confirmed-
    True) -- one boolean meaning "could not tell" read correctly at only one of the two call
    sites. An unnecessary drain and maintenance page on a bench that really is down costs far
    less than silently skipping one that is not (B133), so this reports why rather than vanishing
    the failure (B167), and leaves both call sites to stay on their conservative branch for it."""
    try:
        return MigrationBench(name, benches_dir / name, output=output).running
    except Exception as e:
        output.warning(f"{name}: could not read bench status ({e}); leaving it guarded rather than assuming it's safe.")
        return None


def _current_benches_dir(entry_dir: Path) -> Path:
    """Where benches live RIGHT NOW, by the same rule `frappe_manager/__init__.py` applies at
    import: the new folder if it exists, else the legacy one. Only a caller that was handed a
    custom directory keeps it -- the tests do, and a rename cannot have moved it."""
    if entry_dir not in (CLI_BENCHES_DIRECTORY, CLI_LEGACY_BENCHES_DIRECTORY):
        return entry_dir
    new_dir = CLI_DIR / BENCHES_DIRNAME
    return new_dir if new_dir.is_dir() or not CLI_LEGACY_BENCHES_DIRECTORY.is_dir() else CLI_LEGACY_BENCHES_DIRECTORY


@contextmanager
def migration_guard(
    bench_names: list[str],
    *,
    drain: bool,
    maintenance: bool,
    action: str,
    output: OutputHandler,
    benches_dir: Path = CLI_BENCHES_DIRECTORY,
) -> Iterator[None]:
    """Suspend RQ workers and raise fmx's own maintenance page for every RUNNING name in
    BENCH_NAMES, for the whole guarded block, then resolve each page once the block ends.

    Both are opt-outable (`drain=False` / `maintenance=False`) and neither invents a second
    policy: `drain` is exactly the `rq_suspended` gate `fmx switch`/`fmx restart` use (a timeout
    aborts with nothing changed -- including every page THIS call raised so far -- and names
    `--no-drain`), and `maintenance` writes exactly the fragment `fmx maintenance enable` writes.
    A bench already serving its own page, or already paused by `fmx jobs pause`, is left exactly
    as found: `rq_suspended` already treats a pre-existing suspend as not this call's to resume,
    and the pre-existing-page check below is this function's equivalent for the page.

    Lowering is NOT unconditional: a page is only dropped once the bench behind it can actually
    answer again (a clean run, or a rollback that restored it). A run that stops with the bench
    down -- halted for inspection, or parked mid-switch -- leaves the page up and says so, because
    dropping it there would serve the half-migrated bench directly instead of the page.
    """
    if not bench_names or not (drain or maintenance):
        yield
        return

    from frappe_manager.commands.maintenance._helpers import (
        _bench_domains,
        conf_state,
        proxy_paths,
        write_maintenance_fragments,
    )
    from frappe_manager.services_manager.services import ServicesManager
    from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator
    from frappe_manager.site_manager.site import Bench

    services = None
    dropins = html_host_dir = html_container_dir = None
    raised: list[tuple[str, list[str]]] = []  # (benchname, domains) THIS run itself put a page up for
    stack = ExitStack()
    entered = False
    with stack:
        try:
            for name in bench_names:
                if _bench_is_running(name, benches_dir, output) is False:
                    continue

                if services is None:
                    # Lazy, and shared across every bench this run touches: cheap to build, but
                    # pointless (and in a benches-only test fixture, unsafe to even try) when
                    # nothing in BENCH_NAMES turns out to be running.
                    services = ServicesManager(output_handler=output)
                    services.init()
                    try:
                        _, dropins, html_host_dir, html_container_dir = proxy_paths(
                            SimpleNamespace(obj={"services": services})
                        )
                    except AttributeError:
                        # A proxy created before the webroot mount has no `dirs.html`, and the
                        # services migration is the step that adds it -- so on the very host this
                        # guard most wants to protect, there is nowhere to serve a page from yet.
                        dropins = None
                        output.warning(
                            "This host's proxy predates fmx's maintenance page, so benches answer "
                            "as they are while the migration runs."
                        )

                if maintenance and dropins is not None:
                    domains, domain_ssl, _all = _bench_domains(name)
                    if not any(conf_state(dropins, d) for d in domains):
                        write_maintenance_fragments(
                            name,
                            services,
                            dropins,
                            html_host_dir,
                            html_container_dir,
                            domains,
                            domain_ssl,
                            secrets.token_hex(16),
                        )
                        raised.append((name, domains))

                if drain:
                    try:
                        bench = Bench.get_object(name, services, benches_path=benches_dir, output_handler=output)
                        orchestrator = DeployOrchestrator(bench, output_handler=output)
                    except Exception as e:
                        # The same unreadable compose file `_bench_is_running` already assumed
                        # running over: constructing a Bench from it fails the same way, so there
                        # is nothing safe to drain. A page may already be up for this name (above);
                        # this only gives up on draining it, not on the whole run.
                        output.warning(f"{name}: could not set up the RQ drain ({e}). Continuing without draining it.")
                        continue
                    stack.enter_context(rq_suspended(orchestrator, output, action=action))

            entered = True
            yield
        finally:
            if not entered:
                # Nothing ran (most likely a drain timeout on a LATER bench): every page THIS
                # loop raised comes straight back down, the same "nothing changed" guarantee the
                # drain timeout itself already makes.
                for _name, domains in raised:
                    _lower_page(domains, dropins, services, output)
            else:
                # Re-resolved, never the path captured at entry: `benches_dir` defaults to
                # CLI_BENCHES_DIRECTORY, fixed at import, and the 1.0.0 services migration
                # RENAMES that folder (~/frappe/sites -> ~/frappe/benches) inside this very
                # block. Probing the old path afterwards finds no compose file, reads every
                # bench as down, and leaves the page up over a bench that ran the whole time --
                # measured on a real upgrade, hours later.
                exit_benches_dir = _current_benches_dir(benches_dir)
                for name, domains in raised:
                    status = _bench_is_running(name, exit_benches_dir, output)
                    if status is True:
                        _lower_page(domains, dropins, services, output)
                    elif status is None:
                        # The page stays up because the status could not be READ, which is not the
                        # same as a halted migration: the run may have finished cleanly.
                        output.warning(
                            f"{name}: its state could not be read, so the maintenance page was left up "
                            f"rather than lowered over a bench nobody could check. Fix its compose file, "
                            f"then run 'fmx maintenance disable {name}'"
                        )
                    else:
                        output.warning(
                            f"{name}: migration stopped with the maintenance page still up. "
                            f"Finish or recover the migration, then run 'fmx maintenance disable {name}'."
                        )


def _lower_page(domains: list[str], dropins, services, output: OutputHandler) -> None:
    from frappe_manager.commands.maintenance._helpers import clear_maintenance_fragments

    disabled = clear_maintenance_fragments(dropins, domains)
    if not disabled:
        return
    if services.nginx_controller.reload():
        output.effect(f"Maintenance disabled for: {', '.join(disabled)}")
    else:
        # reload() already warned why -- and right after a FAILED migration the proxy is the
        # likeliest thing to be down, so this is not a rare branch. The fragments are gone from
        # disk but the proxy is still running the OLD config, page included: claiming "disabled"
        # here would leave every bench dark while the run says it put them back.
        output.warning(
            f"Maintenance fragments cleared for: {', '.join(disabled)}, but the proxy did not reload; "
            "it is still serving the maintenance page. Run 'fmx services restart nginx-proxy' to apply it."
        )
