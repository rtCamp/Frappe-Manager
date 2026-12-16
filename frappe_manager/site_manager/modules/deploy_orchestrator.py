"""DeployOrchestrator - image-based switch/rollback pipeline.

Implements the decomposed image deploy (recreate-swap) that ``fmx restart
--migrate`` cannot express in image mode:

    fetch -> pre-flight -> render image compose(new image) -> resolve migrate
    -> maintenance ('drain': before the drain gate; 'migrate': after it,
    before backup, while the site still served the drain; 'never': no page
    at all) -> drain(old) -> backup (quiesced only when a page went up or
    frappe was not running; 'never' takes it live) -> migrate
    (one-shot, new image) -> swap (rolling when the overlap is safe, else
    recreate) -> finalize(resume + site DB ops + maintenance off) -> record
    deployments

Rolling scale-2 is the default web swap whenever a schema step runs: `drain`
and `migrate` both cover it under the maintenance page, `never` is the
operator's own additive assertion. Supervisor stays.
"""

import contextlib
import json
import re
import shlex
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from frappe_manager import COMMON_SITE_CONFIG_FILE, CONTAINER_BENCH_DIR, CONTAINER_SITES_DIR
from frappe_manager.docker import DOCKER_LINE_NOISE, DockerException
from frappe_manager.exceptions import FrappeManagerException, NonInteractiveError
from frappe_manager.logger import get_logger
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.output_manager import blocks
from frappe_manager.services_manager.database_service_manager import (
    DatabaseServerServiceInfo,
    DatabaseServiceManager,
    MariaDBManager,
)
from frappe_manager.services_manager.postgres_service_manager import PostgresManager
from frappe_manager.services_manager.services_exceptions import DatabaseServiceException
from frappe_manager.site_manager.bench_config import (
    BenchRuntime,
    DatabaseConfig,
    DatabaseEngine,
    Deployment,
    Deployments,
    FMBenchEnvType,
    InProgressDeploy,
    SiteMigration,
    SwitchConfig,
    WorkersConfig,
    read_sites_on_disk,
)
from frappe_manager.site_manager.hooks import hook_env, hook_script
from frappe_manager.site_manager.modules import db_probe, db_tls
from frappe_manager.site_manager.modules.compose_shape import (
    REDIS_IDENTITY_TIMEOUT_SECONDS,
    RedisIdentity,
    container_transit_path,
    redis_server_identity,
)
from frappe_manager.site_manager.modules.neighbour_images import neighbour_in_use_images
from frappe_manager.site_manager.modules.proxy_confirm import container_network_ip, wait_for_proxy_upstream_ip
from frappe_manager.utils.docker import host_run_cp, run_command_with_exit_code
from frappe_manager.utils.helpers import ImageRef, pluralise
from frappe_manager.utils.network import DEFAULT_NETWORK_NAME, DEFAULT_PROXY_NAME
from frappe_manager.utils.site import host_bench_dir

if TYPE_CHECKING:
    from frappe_manager.site_manager.site import Bench

BENCH_BIN = "/opt/user/.bin/bench"
FRAPPE_SERVICE = "frappe"
# coreutils `timeout` exits 124 when it kills the wrapped command; that's how a migrate_timeout is detected in _migrate.
TIMEOUT_EXIT_CODE = 124
# 128 + SIGINT: the migrate container shares fmx's process group, so Ctrl-C can kill it first.
INTERRUPTED_EXIT_CODE = 130
# fmx is installed as a uv tool; a bare `python` is not on the exec PATH.
FMX_PYTHON = "/opt/uv-tools/fmx/bin/python"

# Deadlines for confirming a change against the front proxy's OWN rendered config, not a
# sleep guessed to outlast it: jwilder/nginx-proxy's docker-gen re-renders default.conf on a
# container add/remove/connect/disconnect/die event with a 100-500ms debounce (`-wait
# 100ms:500ms`). 15s is generous headroom for exec/subprocess overhead on a loaded host; a
# miss past it means the proxy genuinely never saw the change, not that it was merely slow.
PROXY_CONFIRM_DEADLINE = 15.0
# How long to wait for the front proxy to drop the OLD nginx replica's IP before giving up and
# warning instead of aborting the swap. Measured under continuous load (148,033 requests, 0
# failures): once `_retire_old_nginx` has actually stopped the container, a request still routed
# to its now-closed port is refused immediately, and jwilder/nginx-proxy's own default
# `proxy_next_upstream error timeout` retries that refusal against the live replica inline -- so
# unlike the ADD side (a slow proxy there risks a client reaching a replica that is not ready
# yet), a slow DROP only ever reaches a replica that is already dead, which fails safe. A loaded
# host was seen parking the switch on the strict 15s `PROXY_CONFIRM_DEADLINE` twice with the
# proxy still naming a replica that had quit; 60s gives docker-gen's debounce real room to catch
# up before the swap just proceeds -- the removal/settle steps below never depended on this wait
# finishing anyway.
PROXY_DROP_DEADLINE = 60.0
# `docker stop -t` grace for the OLD nginx replica: its entrypoint traps SIGTERM into its own
# graceful `nginx -s quit; wait` (Docker/nginx/entrypoint.sh), so `docker stop` alone performs
# the graceful shutdown AND bounds it; past this many seconds still up, docker escalates to
# SIGKILL. The shared front proxy's own keepalive connections to this replica are the usual
# reason it does not exit well before then. MUST NOT be preceded by a separate exec'd quit: a
# replica that exits on its own, rather than via `docker stop`, reads to Docker as a crash, and
# the restart policy immediately revives it -- measured serving again for this whole grace a
# second time before `docker stop` (which never triggers the restart policy) finally landed.
NGINX_QUIT_GRACE = 8.0
# Frappe 16 caches the merged common/site config per web worker process for 60s (frappe/config.py
# site_cache), so a `set-config` write is invisible to a request landing in the wrong worker until
# either the reload below lands or the cache ages out -- and the same release made GETs survive
# maintenance_mode by default (`allow_reads_during_maintenance` default True), so without the
# companion key below a health poll would see 200s through an active maintenance window.
ALLOW_READS_DURING_MAINTENANCE_KEY = "allow_reads_during_maintenance"
# Frappe's own maintenance page body (frappe/utils/response.py handle_session_stopped); kept as
# an EXTRA signal alongside the 503 status, not the requirement -- a translated site (`_()`
# renders this in the active language) still answers 503 and must not fail the poll over wording.
MAINTENANCE_PAGE_MARKER = "The system is being updated"
# 15 * 2s = 30s, matching the bounded poll the operator decided on for the maintenance toggle.
MAINTENANCE_POLL_RETRIES = 15
MAINTENANCE_POLL_INTERVAL = 2
# A container just (re)created by a rolling switch, `--previous`, or `fmx restart --recreate`
# has not had its entrypoint write and bind /fm-sockets/frappe.sock yet by the time
# `_reload_frappe_web` needs it -- every OTHER supervisorctl path in fmx waits for exactly this
# (`BenchSupervisor.is_supervisord_running`, scaled to 600s on image runtime -- see
# `BenchOrchestrator`'s own `supervisord_timeout` and `BenchSupervisor.restart_supervisor_service`);
# this one, reached seconds after a switch's own swap, had no wait at all, so its one-shot
# restart/HUP silently no-op'd (exit 4, caught below as a warning only) while the maintenance
# poll above raced the new process's own unassisted 60s config pickup instead. 20 * 1s keeps the
# common already-ready case to one quick status check on MOUNT runtime, where the host already
# owns every file and there is no such startup cost to wait out.
RELOAD_SUPERVISORD_READY_RETRIES = 20
# IMAGE runtime's entrypoint still has real work to do before supervisord binds its socket --
# `update_uid_gid`'s group-share wiring (Docker/frappe/helper-function.sh) measured 12.4s quiet /
# 20.5s under 8-core load at a host uid other than 1000, i.e. routinely PAST the 20s above on a
# busy CI runner -- so a fixed 20s here silently skips the reload on every normal, unloaded
# deploy too. Matches `BenchOrchestrator`'s own 600-vs-30 split exactly, not a new number.
RELOAD_SUPERVISORD_READY_RETRIES_IMAGE = 600
RELOAD_SUPERVISORD_READY_INTERVAL = 1.0
# curl's own `--max-time 5` (or wget's `-T 5`) bounds the probe command itself in both
# `_health_check` and `_curl_maintenance_probe`; this bounds the docker exec call CARRYING
# it, since dispatch/startup overhead on a loaded host is not covered by curl's own timer.
EXEC_PROBE_TIMEOUT_SECONDS = 10
# Both scripts `container_command_runner` runs (the redis identity probe and
# `redis_queue_depth_command`, compose_shape.py) bound their OWN redis socket I/O at
# `REDIS_IDENTITY_TIMEOUT_SECONDS`; this margin covers everything outside that socket call.
CONTAINER_COMMAND_RUNNER_EXEC_MARGIN_SECONDS = 10
# The worker-drain exec's OWN timeout must outlive `[workers].drain_timeout`, which is enforced
# INSIDE the exec'd python (see `drain_workers`) -- or a healthy slow drain that finishes right
# at `drain_timeout` gets killed by the wrapper meant to be ITS safety net. Margin covers
# interpreter startup, `control_rq_workers`, and the final status read around the bounded wait,
# not the wait itself; added to the configured value rather than hardcoded beside it so it
# tracks `drain_timeout` if that setting changes.
DRAIN_EXEC_TIMEOUT_MARGIN_SECONDS = 30
SUPERVISORD_CONF = "/opt/user/supervisord.conf"
# Literal, not bench-derived: BenchSupervisor.generate_supervisor_config renders `bench_name`
# as the fixed string "frappe-bench" regardless of this fm bench's own name.
PROD_WEB_SUPERVISOR_PROGRAM = "frappe-bench-frappe-web"
# Bare, unlike dev: BenchSupervisor._write_split_configs drops every `[group:...]` section from
# the template before the files reach the container, so supervisorctl knows this program by its
# own name and `group:program` answers "no such process" (measured on alok).
# Docker/frappe/frappe-dev.conf: autorestart=false, so HUP (werkzeug's default disposition is to
# die) would leave it dead rather than reloaded -- a plain restart is the only safe reload here.
DEV_WEB_SUPERVISOR_PROGRAM = "frappe-bench-frappe-dev"
# frappe-dev.conf is copied into the image whole, `[group:frappe-bench-dev]` included, so here
# supervisorctl only resolves `group:program`; the bare name answers "no such process".
DEV_WEB_SUPERVISOR_GROUP = "frappe-bench-dev"
# Marks "no prior value" distinctly from a real `allow_reads_during_maintenance` of None/False,
# so clearing maintenance can tell "operator never set this key" from "operator set it to None".
_UNSET = object()


def external_dump_tls_hint(site: str) -> str:
    """What to check when a dump-based step fails on an external database.

    Frappe's ``get_command`` builds every ``mariadb`` and ``mariadb-dump``
    invocation from user, socket, host, port and password alone and never reads
    ``db_ssl_*``, so a dump or restore takes its TLS from an option file and not
    from ``site_config.json``. That is the failure nobody guesses: the site keeps
    connecting happily over TLS while every dump is refused. The bundle is named
    because it is the file a hand-replaced CA leaves stale.
    """
    return (
        "The `mariadb` client that dumps and restores go through does not read db_ssl_* from "
        f"sites/{site}/site_config.json. It takes TLS from the \\[client] section of the option file "
        f"found through MYSQL_HOME, which fmx points at config/tls/{site}/my.cnf for this site. "
        "Check that file, and config/tls/ca-bundle.pem: the bundle is what a CA replaced by hand "
        "leaves stale, and `fmx update <bench> --db-ca PATH` rewrites both."
    )


class DeployError(FrappeManagerException):
    """Raised when an image deploy cannot proceed or fails."""


class RestoreNotConfirmed(DeployError):
    """Raised when the operator declines a dump import into an external schema.

    A subclass rather than a bare DeployError so the two paths can differ: an
    explicit `--restore-db` that is declined aborts the deploy, while fm's own
    insurance restores (`rollback_db`) carry on without the import. Declining to
    write to a database fm does not own must never strand the bench on an image
    it was rolling away from.
    """


class StaleRollbackDigestError(DeployError):
    """``fmx switch --previous`` found a recorded digest that no longer resolves on this daemon.

    Exit 2, like a wrong command line: a rollback runs because production is broken, and
    silently falling back to the tag can hand back "whatever :prod means now" -- which can BE
    the exact bytes being rolled away from, reported as a successful rollback. Refusing and
    naming both ways out (the digest, if the registry still has it; the tag, only if the
    operator knows it is pinned elsewhere) matches how `--previous` already refuses when there
    is no previous image recorded at all: stop and say what to do next, never guess.
    """

    exit_code = 2



class DrainUnavailable(DeployError):
    """Raised when the drain command never ran inside the frappe container.

    A subclass rather than a bare DeployError because the caller has to tell it
    apart from a drain that ran and timed out. Images predating fmx have no
    ``FMX_PYTHON`` at all, so the exec fails in milliseconds; reporting that as
    "drain timed out after 300s" sends the operator to raise a timeout that was
    never the problem, and no timeout can ever make the exec succeed.
    """


class DrainQueueUnreachable(DeployError):
    """Raised when the drain ran but the redis holding the queue did not answer.

    Its own class because it is neither of the two outcomes the gate already knows. Not a
    timeout: the workers are not busy, nobody could ask. Not `DrainUnavailable` either, which
    is warned past because an image without fmx can never drain and the operator has no other
    move; here there IS one, so the gate refuses and names it. The endpoint may be fm's own
    per-bench container or an external `[redis].queue`, and an external one is the likelier
    place to get a host, port, TLS or auth wrong.
    """


class BackgroundTierSwapError(DeployError):
    """Raised when socketio or schedule fails to come up on the new image during a
    rolling swap, after the web tier already committed to it.

    Its own subclass so the caller can tell it apart from a generic swap failure: by this
    point `_rolling_swap`'s own web-tier abort/finish-forward has already run and will not
    run again, so the bench needs the SAME recovery a failed health check uses (rollback or
    park) rather than the generic swap handler's maintenance-only unwind, which would leave
    these two services simply absent.
    """


def _exec_error_text(exc: Exception) -> str:
    """The one useful line out of a failed container exec.

    DockerException stringifies to the whole command, stdout and stderr blocks;
    for an error message the operator reads once, its stderr is the part that
    names the cause (``stat /opt/uv-tools/fmx/bin/python: no such file``).
    """
    stderr = getattr(getattr(exc, "output", None), "stderr", None) or []
    text = " ".join(line.strip() for line in stderr if line.strip())
    return text or str(exc)


def rolling_eligible(maintenance: str, override: bool | None = None) -> bool:
    """Decide whether a deploy may use the rolling web swap.

    ``override`` is the CLI ``--rolling/--no-rolling`` flag (None = auto). Auto mode is now
    ALWAYS rolling-eligible: every ``[switch].maintenance`` value keeps a schema step's replica
    overlap DB-compatible. ``drain`` and ``migrate`` both run the migrate and the swap under an
    active maintenance window (both replicas serve the 503, so old code never executes a real
    request against the migrated schema); ``never`` is the operator's own assertion that the
    migration is additive, which is exactly what makes the overlap safe with no window at all.
    The one case this used to force a recreate-swap for -- a migrate with the window disabled
    while asserting nothing -- cannot be expressed by any of the three values any more, so
    there is nothing left for auto mode to refuse. Only ``--no-rolling`` can still force one.
    """
    assert maintenance in ("drain", "migrate", "never"), maintenance
    return override if override is not None else True


def _apply_worker_pin(workers, ctx) -> list[str]:
    """Project ``ctx`` onto the workers compose via the shared compose_shape specs.

    No-op when the bench has no workers compose. Idempotent; user extras (override.yml /
    non-managed mounts) pass through untouched. Returns the pinned service names, empty when
    the no-op branches are taken.
    """
    from frappe_manager.site_manager.modules.compose_shape import apply_specs, worker_service_specs

    if not workers.compose_path.exists():
        return []
    cfm = workers.compose_file_manager
    svcs = cfm.get_services_list()
    if not svcs:
        return []
    with cfm:
        specs = worker_service_specs(workers.bench.bench_config, svcs, ctx)
        apply_specs(cfm, specs)
    return list(svcs)


def pin_workers_to_current_deployment(workers) -> list[str]:
    """Pin the workers compose to what the bench's RECORD says they should run right now --
    the single writer of the workers compose's ``image:`` (and nginx companion/data binds).
    Derivation lives in ``compose_shape.record_pin``, shared with ``generate_compose``
    (`fm add site`, `fm ssl add`/`remove`, `fm update`'s full recreate): both must resolve the
    same image pair or a park open during one of those could disagree with this one.

    Called two ways, same derivation either way so the file can never disagree with the
    record: a switch/rollback/abort records the image it wants (``DeployOrchestrator._pin_workers``
    writes ``in_progress.worker_image`` first) and then calls this with no argument; every
    bring-up path that runs ``compose up`` against an EXISTING workers compose -- `fm start`,
    worker autostart, adding a site to a live bench, `fm update`'s lighter recreate arm --
    calls this directly to re-affirm against whatever the record currently says, including a
    park still in progress. ``compose up`` recreates a drifted container onto whatever the
    FILE says, not onto the record, so a stale pin (a rolling swap that failed mid-flight, an
    `fm ssl add` that pinned without bringing up) would otherwise silently move the workers
    onto the wrong image the next time any of those run. No-op when the bench has no workers
    compose -- checked BEFORE touching ``workers.bench``, so a double standing in for a
    bench-less workers object still no-ops the same way ``_apply_worker_pin`` would. Idempotent;
    user extras (override.yml / non-managed mounts) pass through untouched. Returns the pinned
    service names, empty when the no-op branches are taken.
    """
    from frappe_manager.site_manager.modules.compose_shape import RenderContext, record_pin

    if not workers.compose_path.exists():
        return []
    image, nginx_image = record_pin(workers.bench.bench_config)
    return _apply_worker_pin(workers, RenderContext(deploy_image=image, deploy_nginx_image=nginx_image))


def _parse_app_names(lines) -> set[str]:
    """Parse app names out of ``bench list-apps`` or an ``apps/`` directory listing.

    Both surfaces are one-name-per-line with optional trailing columns, so the
    rule is the same for both: take the first whitespace token when it is a valid
    (lowercase) app module name. That drops ``bench list-apps`` headers and noise,
    and in a directory listing it drops anything that is not an app (``.git``,
    ``README.md``, ``requirements.txt``) because a dot cannot appear in a module
    name."""
    names: set[str] = set()
    for line in lines or []:
        tokens = line.strip().split()
        if tokens and re.fullmatch(r"[a-z][a-z0-9_]*", tokens[0]):
            names.add(tokens[0])
    return names


def _new_apps(wanted: list[str], installed: set[str]) -> list[str]:
    """Apps in ``wanted`` (image/config order) not present in ``installed``."""
    return [a for a in wanted if a not in installed]


def plan_release_prune(history: list, keep: int) -> tuple[list, list]:
    """Split deploy history into ``(kept, pruned)`` -- pure newest-``keep`` rows.

    Rows are audit lines only; artifact safety (images/dumps a live image still
    needs) is decided separately by :func:`plan_artifact_removal`.
    """
    keep = max(1, keep)
    if len(history) <= keep:
        return list(history), []
    return list(history[-keep:]), list(history[:-keep])


def plan_artifact_removal(kept: list, pruned: list, protected_images: set[str]) -> tuple[list[str], list[str]]:
    """``(backup_paths, images)`` safe to delete for the pruned rows.

    A backup survives while ANY kept row references it. An image -- a pruned row's
    ``app_image`` OR its ``nginx_image`` companion -- survives while that SAME reference
    is also a kept row's ``app_image``/``nginx_image``, or is in the protected set
    (current/previous app + nginx, apps_from, base_image): pruning must never orphan an
    image the bench could still switch back to.

    The two images on one pruned row are refcounted INDEPENDENTLY, not as a pair: an old
    release's app image is routinely unique to it while its nginx companion is the one
    stock image every release -- and every OTHER bench -- shares, so the companion must
    stay even when the app image it arrived with goes, and goes even when the app image
    it arrived with stays protected for an unrelated reason (``apps_from``/``base_image``
    never deploy a baked nginx companion, so protecting the app image there is not a
    reason to protect its pair too).

    ``images`` keeps each pruned row's own (app, nginx) order, oldest row first, rather
    than a plain alphabetical sort: that is the order `fmx prune --dry-run` prints them
    in, and a row's own companion belongs right after its app image.

    A row records one dump per SITE, so the backup sets are flattened across every
    site: a multi-site row whose dumps are all still referenced by a kept row
    must lose none of them, and one whose dumps are not must lose all of them.

    Neighbour benches are NOT considered here: that scan reads disk and belongs to the
    caller (``DeployOrchestrator.prune_releases``), which also decides what an unreadable
    neighbour means for the run.
    """
    kept_backups = {path for entry in kept for path in entry.backups.values()}
    backups = sorted({path for entry in pruned for path in entry.backups.values()} - kept_backups)

    kept_images = {entry.app_image for entry in kept} | {entry.nginx_image for entry in kept if entry.nginx_image}
    # A kept row's recorded digest counts as kept: after a rollback the live row names
    # `repo@sha256:...`, and without this a later row naming that same digest would be handed to
    # `rmi`. The inverse, an older row holding `repo:tag` for bytes the live row now names by
    # digest, is NOT resolved here: telling those apart needs the daemon, and this is a pure
    # function. Docker refuses `rmi` while a container holds the image, so a running bench is
    # safe either way; a stopped one can still lose that tag.
    kept_images |= {digest for digest in (getattr(entry, "app_digest", None) for entry in kept) if digest}
    kept_images |= protected_images

    images: list[str] = []
    seen: set[str] = set()
    for entry in pruned:
        for image in (entry.app_image, entry.nginx_image):
            if image and image not in kept_images and image not in seen:
                seen.add(image)
                images.append(image)

    return backups, images


class DeployOrchestrator:
    """Runs the image deploy / rollback pipeline for a single bench."""

    def __init__(self, bench: "Bench", output_handler: OutputHandler | None = None):
        self.bench = bench
        self.config = bench.bench_config
        self.switch_config = self.config.switch
        self.workers_config = self.config.workers or WorkersConfig()
        # The primary site: kept because bench-wide calls that must name SOME site
        # (`set-config -g`, the worker pin, the hook env's SITE_NAME) use this regardless
        # of how many sites the bench serves.
        self.site = bench.site_name
        # Every site the bench serves, primary first; schema-grade steps (backup, restore,
        # migrate, install-apps, config merges, cache clears) walk this list only. Directories
        # `unmanaged_site_dirs` reports are never touched -- fm doesn't migrate a schema it
        # disclaimed ownership of.
        self.sites = list(self.config.site_names)
        self.bench_path = Path(bench.path)
        self.docker = bench.docker_client
        # bench-migrate outcome + persisted log paths; exported to hook env so
        # after_migrate hooks (which also run on FAILURE) can ship notifications.
        self._migrate_status: str | None = None
        self._migrate_log_host: Path | None = None
        self._migrate_log_container: str | None = None
        # None under a custom [switch].migrate_command, which runs once for the whole bench.
        self._migrate_interrupted_site: str | None = None
        # Terminal deploy outcome + rollback reason, set during a deploy and read by the
        # after_switch hook that fires once at the end (see deploy / _deploy_impl).
        self._deploy_outcome: str | None = None
        self._rollback_reason: str | None = None
        self.compose = bench.compose_file_manager
        self.docker_ops = bench.docker_ops
        self.output = output_handler or get_global_output_handler()
        self.logger = get_logger(component="deploy")
        # In-memory fallback for a NON-parked `set_maintenance_mode` (no `[deployments.in_progress]`
        # open, e.g. `fm update`'s redis-queue cutover): when a park IS open, the SAME found value
        # is instead persisted onto its `InProgressDeploy`, which survives a kill between the `(1)`
        # and `(0)` calls -- this instance's own fields do not. Set by `set_maintenance_mode(1)`,
        # consumed by the matching `set_maintenance_mode(0)`: `_UNSET` means the key was absent (so
        # clearing REMOVES it); any other value is what an operator had there themselves (so
        # clearing RESTORES it, never leaves fm's own 0 behind).
        self._allow_reads_prior: object = _UNSET
        # True only between a `set_maintenance_mode(1)` that touched the companion key and the
        # `set_maintenance_mode(0)` that undoes it -- a bare `(0)` with no matching `(1)` in this
        # instance's lifetime (an operator's own pre-existing maintenance_mode) must leave the key
        # alone entirely, never remove or restore something this run never touched.
        self._allow_reads_touched = False
        # Set by `_deploy_impl` itself (not by `set_maintenance_mode`'s own body) right before the
        # call that raises the page for THIS run: `_unwind_maintenance` reads this to decide
        # whether an abort has anything of ITS OWN to clear, as opposed to a park's own earlier
        # `maintenance_recorded`. Reset at the top of every `_deploy_impl` call.
        self._maintenance_touched_this_run = False
        # The reference to WRITE into the deploy record when it differs from what is deployed:
        # a digest-pinned rollback runs `repo@sha256:...` and records the tag it came from. Set
        # per run by `_deploy_impl`, so nothing leaks between two deploys on one object.
        self._record_as: str | None = None


    def _require_image_mode(self) -> None:
        if self.config.runtime != BenchRuntime.image:
            raise DeployError(
                f"Bench '{self.bench.name}' is not in image runtime "
                f"(runtime={self.config.runtime.value}). Set runtime = 'image'.",
            )
        if not self.config.image:
            raise DeployError("No image configured; set top-level image (or --app-image).")
        self.switch_config = self.config.switch or SwitchConfig()
        self.workers_config = self.config.workers or WorkersConfig()

    def _switch_hook(self, name, host=False):
        hooks = self.switch_config.hooks
        if hooks is None:
            return None
        return getattr(hooks.host if host else hooks, name, None)

    def _config_path(self) -> Path:
        return Path(self.config.root_path)

    def _frappe_running(self) -> bool:
        try:
            statuses = self.docker.compose.get_all_services_status()
            containers = self.compose.get_container_names()
            target = containers.get(FRAPPE_SERVICE)
            return any(s.get("Name") == target and s.get("State") == "running" for s in statuses)
        except Exception:
            return False

    def _rolling_render_stuck(self) -> bool:
        """Whether the main compose is still in the SCALED, ``container_name``-less shape a
        rolling swap's render leaves on the web services while it runs -- the canonical render
        restores it once the swap finishes, so finding it here means an EARLIER swap was killed
        mid-flight.

        Re-entering ``_rolling_swap`` on top of that cannot tell its own new replica apart from
        the one the killed attempt already brought up (both already exist, so nothing reads as
        "new") and aborts into a dead end that leaves the same stuck shape behind. The
        recreate-swap has no such problem -- the canonical render it already always does reduces
        straight to one correctly-named container per service -- so callers route to it instead
        of retrying rolling. Thin wrapper over the shared check
        (``compose_shape.rolling_render_stuck``) so this and `bench_orchestrator`'s own shape
        heal cannot drift on what "stuck" means.
        """
        from frappe_manager.site_manager.modules.compose_shape import rolling_render_stuck

        return rolling_render_stuck(self.compose)

    def _exec_frappe(self, command: str, user: str = "frappe", exec_timeout: float | None = None):
        # No default here: most callers (installs, config writes, app lists) legitimately run
        # long or are already covered elsewhere -- only a caller that has reasoned about its
        # own bound passes one.
        return self.docker.compose.exec(
            service=FRAPPE_SERVICE,
            command=command,
            user=user,
            workdir=CONTAINER_BENCH_DIR,
            stream=False,
            exec_timeout=exec_timeout,
        )

    def _refuse_redis_identity_collision(self) -> None:
        """Container-side second gate for the collision ``validate_redis_endpoints`` cannot see
        from the host (see that docstring, and ``BenchSiteManager.check_redis_identity_collision``,
        its twin at create time): a hostname and its own IP, or two CNAMEs, naming ONE live server.

        Called as the very first thing ``deploy()`` does, before the fetch, the pre-flight boot
        check, the compose snapshot, or ANY mutation -- the cheapest point in the whole pipeline
        to abort, because nothing below has happened yet that a refusal would have to unwind. A
        migrate or a restore mutates the schema under running code the same way the mass cache
        delete does at restore/clear-cache time; catching the collision here means a bad
        ``[redis]`` pair fails the deploy outright instead of the queue.

        Only for a bench with an external ``[redis]``. ``RedisIdentity.UNKNOWN`` never refuses --
        see ``redis_server_identity``'s docstring -- and is logged at DEBUG, not warned: nothing
        here is actionable by the operator when a managed provider or a proxy in front of redis
        restricts ``INFO``, and ``validate_redis_endpoints`` already gave them the operator-facing
        signal for the shapes the host-side string check can see.
        """
        redis_config = self.config.redis
        # Only when BOTH sides are external. A split has one side on fm's own container, so the
        # two endpoints cannot be the same server by construction and there is nothing to probe.
        if redis_config is None or not (redis_config.cache and redis_config.queue):
            return
        result = redis_server_identity(redis_config.cache, redis_config.queue, self.container_command_runner())
        if result.identity is RedisIdentity.SAME:
            raise DeployError(
                f"redis [cache] and [queue] are the same live server for bench '{self.bench.name}': "
                f"{result.detail}. A restore's or migrate's cache clear would empty the queue along "
                "with it. Refusing before any change; fix [redis].cache/[redis].queue and retry."
            )
        if result.identity is RedisIdentity.UNKNOWN:
            self.logger.debug(f"{self.bench.name}: redis identity check inconclusive: {result.detail}")

    def container_command_runner(self) -> Callable[[str], str]:
        """Adapts ``_exec_frappe`` to the ``Runner`` contract ``redis_server_identity`` expects:
        one command in, its combined output text out, never raising."""

        def run(command: str) -> str:
            try:
                # Both scripts this runner executes -- the redis identity probe and
                # `redis_queue_depth_command` -- bound their OWN redis socket I/O at
                # `REDIS_IDENTITY_TIMEOUT_SECONDS`; this margin covers everything OUTSIDE that
                # socket call (interpreter/import startup, docker exec dispatch) so the exec
                # itself can never outlast a wedged daemon. Without it a hung exec freezes
                # `_wait_for_empty_queue`'s "N job(s) left" counter solid -- indistinguishable
                # from a merely slow drain -- instead of reporting "unreadable" and moving on.
                output = self._exec_frappe(
                    command, exec_timeout=REDIS_IDENTITY_TIMEOUT_SECONDS + CONTAINER_COMMAND_RUNNER_EXEC_MARGIN_SECONDS
                )
            except DockerException as e:
                return "\n".join(e.output.combined) if e.output else str(e)
            return "\n".join(output.combined) if output else ""

        return run

    def set_maintenance_mode(self, value: int, *, enable_confirm_required: bool = True) -> None:
        """Frappe's own `maintenance_mode`, not fm's nginx page.

        Public because `fm update`'s redis-queue cutover needs it: this is the flag that makes
        `is_scheduler_inactive` true (frappe/utils/scheduler.py), so it stops the scheduler
        enqueuing -- which is what lets a backlog drain to zero instead of being topped up every
        minute. `fm maintenance` writes only the nginx 503 block and does NOT set this.

        Turning ON also forces `allow_reads_during_maintenance` to 0 (Frappe 16 defaults it to
        True, which would otherwise serve 200s straight through the window), reloads the web
        process so the write is not stuck behind Frappe's 60s per-worker config cache (see the
        module-level comment above `ALLOW_READS_DURING_MAINTENANCE_KEY`), and -- ONLY while a
        switch has a park open (`self._in_progress()`) -- also pauses `pause_scheduler` alongside
        it, the belt `set_scheduler_paused` describes: a switch's OWN maintenance window needs
        that same protection against an operator clearing `maintenance_mode` by hand mid-migrate.
        Every non-switch caller (restart/update/apps add/stop) already gets that from
        `worker_drain.frappe_maintenance_mode`, which would otherwise pause it a second time.
        A bounded poll then confirms the site actually answers the maintenance page before this
        returns; failing that raises, so a caller mid-switch aborts before anything schema-level
        runs instead of trusting a page that was never really up. ``enable_confirm_required=False``
        (set only when resuming a park whose OWN earlier health gate already found these exact
        live containers unresponsive -- see ``_deploy_impl``'s ``resolving_dead_health_gate_park``)
        turns that abort into a warning instead: the container being polled is already known dead,
        so nobody is being served an unprotected site while the schema step runs, which is the one
        thing the confirm exists to catch.

        What this call finds BEFORE touching anything -- `allow_reads_during_maintenance`'s prior
        value (or its absence), and whether `maintenance_mode`/`pause_scheduler` were already on --
        is recorded onto `[deployments.in_progress]`, if a park is open, the FIRST time this runs
        for it; a finish/go-back retry on an already-parked switch calls this again and must NOT
        re-read fm's own earlier writes as if they were the operator's, so a retry reuses what got
        recorded instead. That record is what lets turning OFF restore exactly what was found EVEN
        FROM A DIFFERENT PROCESS: a kill between the ON call and the OFF call loses this instance's
        `_allow_reads_prior`/`_allow_reads_touched`, but not the persisted copy. Turning OFF with no
        park open (or one this run never actually toggled) falls back to this instance's own
        in-memory record, exactly as before.

        Turning OFF restores whatever `allow_reads_during_maintenance` held (or removes the key if
        it was added fresh), leaves `maintenance_mode`/`pause_scheduler` ALONE if either was already
        on when found (an operator's own flag is not this call's to drop), reloads the web process
        again, and polls for a real 200/404 -- but only when `maintenance_mode` is actually being
        cleared, and only WARNS if that poll never succeeds, since the maintenance window is
        already over either way.
        """
        ip = self._in_progress()
        if value:
            if ip is not None and ip.maintenance_recorded:
                self._allow_reads_prior = ip.allow_reads_prior if ip.allow_reads_prior_present else _UNSET
                self._allow_reads_touched = True
            else:
                prior = self.bench.get_common_bench_config().get(ALLOW_READS_DURING_MAINTENANCE_KEY, _UNSET)
                self._allow_reads_prior = prior
                self._allow_reads_touched = True
                if ip is not None:
                    ip.maintenance_recorded = True
                    ip.maintenance_mode_already_on = self.maintenance_mode_already_on()
                    ip.pause_scheduler_already_on = self.scheduler_paused_already_on()
                    ip.allow_reads_prior_present = prior is not _UNSET
                    ip.allow_reads_prior = None if prior is _UNSET else prior
                    self._save_in_progress()
            self._exec_frappe(f"{BENCH_BIN} --site {self.site} set-config -g maintenance_mode {value}")
            self.bench.set_common_bench_config({ALLOW_READS_DURING_MAINTENANCE_KEY: 0})
            if ip is not None:
                self.set_scheduler_paused(1)
            reloaded = self._reload_frappe_web()
            if not self._wait_for_maintenance_state(enabled=True):
                reload_blame = (
                    " (the web process reload itself failed, so the config write never reached "
                    "the running worker)"
                    if not reloaded
                    else ""
                )
                message = (
                    f"{self.site} never answered the maintenance page within "
                    f"{MAINTENANCE_POLL_RETRIES * MAINTENANCE_POLL_INTERVAL}s of enabling maintenance "
                    f"mode{reload_blame}"
                )
                if enable_confirm_required:
                    raise DeployError(f"{message}; aborting before anything schema-level runs.")
                self.output.warning(
                    f"{message}; proceeding anyway -- recovering a park whose live containers "
                    "already failed their own health check, so there is no live, unprotected site "
                    "left for this confirm to protect."
                )
        else:
            restore_maintenance = True
            restore_scheduler = True
            if ip is not None and ip.maintenance_recorded:
                self._allow_reads_touched = True
                self._allow_reads_prior = ip.allow_reads_prior if ip.allow_reads_prior_present else _UNSET
                restore_maintenance = not ip.maintenance_mode_already_on
                restore_scheduler = not ip.pause_scheduler_already_on
            if restore_maintenance:
                self._exec_frappe(f"{BENCH_BIN} --site {self.site} set-config -g maintenance_mode {value}")
            if self._allow_reads_touched:
                if self._allow_reads_prior is _UNSET:
                    self._remove_common_config_key(ALLOW_READS_DURING_MAINTENANCE_KEY)
                else:
                    self.bench.set_common_bench_config({ALLOW_READS_DURING_MAINTENANCE_KEY: self._allow_reads_prior})
                self._allow_reads_touched = False
                self._allow_reads_prior = _UNSET
            if ip is not None and restore_scheduler:
                self.set_scheduler_paused(0)
            reloaded = self._reload_frappe_web()
            if restore_maintenance and not self._wait_for_maintenance_state(enabled=False):
                reload_blame = " (the web process reload itself failed)" if not reloaded else ""
                self.output.warning(
                    f"{self.site} did not answer 200/404 within "
                    f"{MAINTENANCE_POLL_RETRIES * MAINTENANCE_POLL_INTERVAL}s of clearing maintenance "
                    f"mode{reload_blame}; it may still be warming up."
                )


    def maintenance_mode_already_on(self) -> bool:
        """Whether `maintenance_mode` was already on before THIS run's own `set_maintenance_mode(1)`
        -- an operator's own flag, or an earlier leftover. Read off the same cached
        common_site_config.json `set_maintenance_mode` already reads for the allow-reads companion
        key, so `frappe_maintenance_mode` can tell whether clearing it at the end is this run's to do.
        """
        return bool(self.bench.get_common_bench_config().get("maintenance_mode"))

    def scheduler_paused_already_on(self) -> bool:
        """Whether `pause_scheduler` was already on before THIS run's own set -- `maintenance_mode`'s
        own already-on state does NOT answer this: a bench can have either key on independently of
        the other, so each needs its own prior-state read (`worker_drain.frappe_maintenance_mode`
        used to decide both keys' clears off `maintenance_mode_already_on` alone, wrongly coupling
        them). Read off the same cached common_site_config.json the maintenance-mode twin reads.
        """
        return bool(self.bench.get_common_bench_config().get("pause_scheduler"))

    def _reload_supervisord_ready_retries(self) -> int:
        """Retry count for `_wait_for_reload_supervisord_ready`, scaled exactly like
        `BenchOrchestrator`'s own `supervisord_timeout` and
        `BenchSupervisor.restart_supervisor_service`'s `wait_timeout`: image runtime's entrypoint
        has real group-share wiring to do before supervisord binds its socket (measured up to
        20.5s under load -- see `RELOAD_SUPERVISORD_READY_RETRIES_IMAGE`), mount runtime does not.
        """
        if self.config.runtime == BenchRuntime.image:
            return RELOAD_SUPERVISORD_READY_RETRIES_IMAGE
        return RELOAD_SUPERVISORD_READY_RETRIES

    def _wait_for_reload_supervisord_ready(self) -> bool:
        """Whether the frappe container's supervisord is up and answering `supervisorctl`,
        polled up to `_reload_supervisord_ready_retries() * RELOAD_SUPERVISORD_READY_INTERVAL`
        seconds. Same signal `BenchSupervisor.is_supervisord_running` uses for every OTHER
        supervisorctl path: a `status all` that answers AT ALL -- even a non-zero exit naming
        real programs -- means `/fm-sockets/frappe.sock` exists and the daemon is listening,
        which is everything `_reload_frappe_web`'s own one-shot restart/HUP need. A container
        just (re)created has not bound that socket yet, so `status all` instead fails with
        "no such file" (or "connection refused"), which names no program and is told apart from
        a real status failure by that absence.
        """
        status_command = f"supervisorctl -c {SUPERVISORD_CONF} status all"
        retries = self._reload_supervisord_ready_retries()
        for attempt in range(retries):
            try:
                self._exec_frappe(status_command)
            except DockerException as e:
                if any("frappe-bench" in line for line in (e.output.combined if e.output else [])):
                    return True
            else:
                return True
            if attempt + 1 < retries:
                time.sleep(RELOAD_SUPERVISORD_READY_INTERVAL)
        return False

    def _reload_frappe_web(self) -> bool:
        """Make the running web process see the config write just made, instead of waiting out
        Frappe's 60s per-worker cache. Prod's gunicorn master (program
        `frappe-bench-frappe-web`) takes a graceful HUP: it forks fresh workers with an empty
        cache while draining the old ones under `fm-web-server.sh`'s `--graceful-timeout`, so the
        master and supervisor's own state are untouched. Dev's werkzeug server (program
        `frappe-bench-frappe-dev`) does not survive HUP -- `autorestart=false` there means it
        would stay dead -- so it gets a plain supervisor restart instead. Best-effort in the
        sense that a failure here does not itself raise -- the poll right after this is the real
        gate -- but it IS surfaced: logged via `output.warning` here, and the caller's own return
        value tells `set_maintenance_mode` whether a subsequent poll failure traces back to this
        reload never landing, so that failure is named in its error instead of swallowed into an
        identical-looking timeout.

        Dev's program sits inside a supervisor group, prod's does not (fmx strips groups when it
        writes the prod configs), so the two are addressed differently; a wrong name makes
        `supervisorctl` exit non-zero and the write never reaches the running worker.

        Reached seconds after a rolling swap or recreate, on EITHER branch: the container's
        entrypoint may not have bound `/fm-sockets/frappe.sock` yet, which makes a one-shot
        `supervisorctl` silently no-op (exit 4) instead of actually reloading, so
        `_wait_for_reload_supervisord_ready` closes that gap first. Sharing the same outer
        `try` as the reload command itself: anything that escapes the readiness wait (today,
        only a `DockerException` it does not recognise as "answered" ever reaches it, since its
        own loop retries those) is blamed here exactly like a failed reload command would be,
        never left to crash the switch instead of producing the warning `set_maintenance_mode`
        is built to carry forward.
        """
        if self.config.environment_type == FMBenchEnvType.dev:
            command = (
                f"supervisorctl -c {SUPERVISORD_CONF} restart "
                f"{DEV_WEB_SUPERVISOR_GROUP}:{DEV_WEB_SUPERVISOR_PROGRAM}"
            )
        else:
            command = f"supervisorctl -c {SUPERVISORD_CONF} signal HUP {PROD_WEB_SUPERVISOR_PROGRAM}"
        try:
            if not self._wait_for_reload_supervisord_ready():
                wait_seconds = self._reload_supervisord_ready_retries() * RELOAD_SUPERVISORD_READY_INTERVAL
                self.output.warning(
                    f"Supervisord for {self.site} was not answering commands within {wait_seconds:.0f}s "
                    "of a (re)create; skipped the web process reload -- it may take up to 60s to see "
                    "the maintenance-mode change."
                )
                return False
            self._exec_frappe(command)
        except Exception as e:
            self.output.warning(
                f"Could not reload the web process for {self.site} ({e}); it may take up to 60s "
                "to see the maintenance-mode change."
            )
            return False
        return True

    def _curl_maintenance_probe(self) -> tuple[str, str]:
        """(body, http_code) off the in-container curl probe for THIS site. Both environments'
        web process route by `Host:` header to pick a site -- gunicorn in prod, werkzeug's
        `bench serve` in dev on anything but a single-site bench pinned to `default_site` -- the
        same rule `_settle_proxy_upstream`'s front-proxy probe already follows, so the header is
        unconditional, not prod-only. Reads `self.site`, the one THIS call is toggling
        maintenance for, rather than `bench.primary_domain`: the two happen to be the same bench
        attribute today, but naming the actual site here keeps this probe honest if that ever
        stops being true on a multi-site bench."""
        command = (
            f"curl -s --max-time 5 -H 'Host: {self.site}' "
            "-w '\\nFM_MAINTENANCE_CODE:%{http_code}' http://localhost:80"
        )
        result = self._exec_frappe(command, exec_timeout=EXEC_PROBE_TIMEOUT_SECONDS)
        code = ""
        body_lines: list[str] = []
        for line in getattr(result, "stdout", None) or []:
            if line.startswith("FM_MAINTENANCE_CODE:"):
                code = line[len("FM_MAINTENANCE_CODE:") :].strip()
            else:
                body_lines.append(line)
        return "\n".join(body_lines), code

    def _wait_for_maintenance_state(self, enabled: bool) -> bool:
        """Poll until the site's own answer matches `enabled`: a direct 503 (Frappe's own page is
        the only thing that can answer this probe with one) when turning on -- the English
        ``MAINTENANCE_PAGE_MARKER`` is an extra signal, not required, since a translated site never
        shows it -- and a plain 200/404 when turning off."""
        for i in range(MAINTENANCE_POLL_RETRIES):
            try:
                body, code = self._curl_maintenance_probe()
                if enabled and (code == "503" or MAINTENANCE_PAGE_MARKER in body):
                    return True
                if not enabled and code in ("200", "404"):
                    return True
            except Exception as e:
                self.logger.debug(f"maintenance poll attempt {i + 1}: {e}")
            time.sleep(MAINTENANCE_POLL_INTERVAL)
        return False

    def _remove_common_config_key(self, key: str) -> None:
        """Delete `key` from `common_site_config.json` outright. `bench set-config` has no
        unset, and `set_common_bench_config`'s merge (`save_dict_to_file`) can only add/overwrite
        a key, never drop one -- restoring "absent" needs a direct host-side rewrite."""
        path = host_bench_dir(self.bench_path) / "sites" / COMMON_SITE_CONFIG_FILE
        try:
            data = json.loads(path.read_text())
        except Exception as e:
            self.output.warning(f"Could not read {COMMON_SITE_CONFIG_FILE} to drop '{key}' ({e}); leaving it in place.")
            return
        if key in data:
            del data[key]
            path.write_text(json.dumps(data))

    def set_scheduler_paused(self, value: int) -> None:
        """Frappe's `pause_scheduler`, the other half of `is_scheduler_inactive`.

        Set alongside `maintenance_mode` wherever fm needs the scheduler to stop enqueuing: by
        `worker_drain.frappe_maintenance_mode` for restart/update/apps add/stop, and by
        `set_maintenance_mode` itself for a switch's own park window. `maintenance_mode` alone
        already satisfies that predicate (frappe/utils/scheduler.py), so this is belt AND a
        statement of intent: pausing the scheduler is the part fm actually wants, while the 503 is
        a side effect it tolerates. It also survives an operator clearing `maintenance_mode` by
        hand mid-operation, which would otherwise silently let the scheduler refill a queue fm is
        trying to empty.

        Cleared the same way it is set. Note frappe REFUSES to re-enable the scheduler through
        `enable_scheduler` while maintenance_mode is on, but `pause_scheduler` is a plain config
        key, so writing 0 is always safe regardless of the order the two are cleared in.
        """
        self._exec_frappe(f"{BENCH_BIN} --site {self.site} set-config -g pause_scheduler {value}")

    def _fetch_image(self, image: str, nginx_image: str, *, force: bool = False) -> None:
        """Ensure ``image`` and its resolved companion ``nginx_image`` are present on the
        target daemon.

        Delegates to the shared ``transport.fetch_image``; ``TransportError`` is re-raised as
        ``DeployError`` to preserve deploy's error contract. The companion is resolved by the
        caller (``_resolve_nginx_image``) before this runs -- never derived here.

        ``force`` carries `fmx switch --pull` down to the fetch: without it a republished tag
        resolves locally and the swap redeploys the bytes already running, reporting success.
        """
        from frappe_manager.site_manager.modules.transport import TransportError, fetch_image

        try:
            fetch_image(self.docker, image, nginx_image, output=self.output, force=force)
        except TransportError as e:
            raise DeployError(str(e)) from e

    def _resolve_nginx_image(self, image: str, explicit: str | None) -> str:
        """Where ``image``'s nginx companion comes from, in order (there is no fourth source,
        and nothing is ever computed):

        1. ``explicit``, when already known -- an operator's ``--nginx-image``, or a companion
           this orchestrator already recorded for this exact image (``deployments.current``).
        2. The ``fm.nginx.image`` label baked into ``image`` -- pulled first, since the label
           lives INSIDE the image and cannot be read before it is local.
        3. Refuse, naming ``--nginx-image``, the bench, and the image: reached for a third-party
           image, or one baked by an fm that predates the label.
        """
        if explicit:
            return explicit
        from frappe_manager.site_manager.modules.transport import TransportError, resolve_recorded_nginx_image

        try:
            companion = resolve_recorded_nginx_image(self.docker, image, output=self.output)
        except TransportError as e:
            raise DeployError(str(e)) from e
        if companion:
            return companion
        raise DeployError(
            f"'{image}' carries no recorded nginx companion for bench '{self.bench.name}': fmx does not "
            "guess a companion's name, and this image predates the fm.nginx.image label or was not "
            "built by fmx. Pass --nginx-image to name it explicitly."
        )


    def _health_check(self, retries: int | None = None, interval: int = 2) -> bool:
        retries = self._startup_retries(interval) if retries is None else retries
        self._last_health_answer = None
        for i in range(retries):
            try:
                result = self.docker.compose.exec(
                    service=FRAPPE_SERVICE,
                    command='curl -s --max-time 5 -o /dev/null -w "%{http_code}" http://localhost:80',
                    user="frappe",
                    stream=False,
                    expected_failure=True,
                    exec_timeout=EXEC_PROBE_TIMEOUT_SECONDS,
                )
                code = "".join(result.stdout).strip()
                if code:
                    self._last_health_answer = code
                # 503 = maintenance page (server up, migrate window); finalize clears it after the gate passes.
                if code in ("200", "404", "503"):
                    return True
            except Exception as e:
                self.logger.debug(f"health check attempt {i + 1}: {e}")
            time.sleep(interval)
        return False

    def _health_check_answer_text(self) -> str:
        """What a give-up health-check message names as evidence: the last HTTP code curl got
        back from any attempt, or "no answer" when every attempt raised or timed out before one
        came back."""
        code = getattr(self, "_last_health_answer", None)
        return f"HTTP {code}" if code else "no answer"

    def _ensure_nginx(self) -> tuple[bool, str | None]:
        """(Re)start nginx once frappe is up. nginx aborts with ``[emerg] host
        not found in upstream "frappe:80"`` if it wins the startup race, so this
        re-runs ``up`` for nginx after the frappe upstream resolves.

        Returns (started, error text): swallowing this entirely used to let a recreate-swap
        print "New containers are healthy" with nginx dead and nothing serving the site. The
        error text lets the deploy's own finalize name the cause instead of just this warning.
        """
        try:
            self.docker.compose.up(services=["nginx"], detach=True, pull="never", stream=False)
        except Exception as e:
            self.output.warning(f"Could not start nginx for {self.config.name}: {e}; the site is not being served")
            time.sleep(3)
            return False, str(e)
        self.output.effect("Started nginx")
        time.sleep(3)
        return True, None


    def _raw_compose(self, *args: str):
        """Run a raw ``docker compose`` subcommand against the bench compose.

        The wrapper's ``up`` cannot express ``--scale``, so the rolling path
        builds compose commands directly."""
        cmd = list(self.docker.compose.docker_compose_cmd) + list(args)
        return run_command_with_exit_code(cmd, stream=False, capture_output=True)

    def _raw_docker(self, *args: str, expected_failure: bool = False, timeout: float | None = None):
        # Most `_raw_docker` callers (stop, rm, rename, inspect) have no bound reasoned about
        # yet and must stay unbounded rather than inherit one silently.
        return run_command_with_exit_code(
            ["docker", *args], stream=False, capture_output=True, expected_failure=expected_failure, timeout=timeout
        )

    def _compose_ps_ids(self, service: str, *, include_stopped: bool = False) -> list[str]:
        out = self._raw_compose("ps", "-q", *(["--all"] if include_stopped else []), service)
        return [ln.strip() for ln in out.stdout if ln.strip()]

    def _scale(self, scales: dict[str, int]) -> None:
        """``compose up -d --no-recreate`` at the given per-service replica counts.

        ``--no-recreate`` keeps the old (old-image) container in place and only
        adds the new replica; the compose file is already pinned to the new image.

        A non-zero compose exit never comes back as an exit code: the capturing
        path raises DockerException while the output is drained. Translate it to
        DeployError so the swap aborts through ``_rolling_swap``'s handler
        instead of a raw DockerException escaping with the compose still in the
        rolling (container_name-less) render."""
        args = ["up", "-d", "--no-recreate", "--pull", "never"]
        for svc, n in scales.items():
            args += ["--scale", f"{svc}={n}"]
        try:
            self._raw_compose(*args)
        except DockerException as e:
            raise DeployError(f"compose scale {scales} failed: {e}") from e

    def _new_container_id(self, service: str, old_ids: list[str]) -> str | None:
        # Stopped included: a replica that crashed on start must still be found, so the abort removes it.
        for cid in self._compose_ps_ids(service, include_stopped=True):
            if cid not in old_ids:
                return cid
        return None

    def _startup_retries(self, interval: int) -> int:
        """How many polls the configured startup budget buys.

        `[switch].startup_timeout` is a TOTAL boot budget, in docker's `--start-period` sense, not
        docker's `--timeout` (which is per-check). Kubernetes spells the same thing as
        `failureThreshold * periodSeconds`, and this is that product read backwards: the interval
        stays internal because nobody needs to tune poll frequency, only patience.
        """
        return max(1, self.switch_config.startup_timeout // interval)

    # Shared health probe: curl where available, wget's `-S` header dump otherwise (images
    # don't always ship both). --max-time/-T bounds it so a container that accepts the
    # connection and never answers -- gunicorn deadlocked on a DB lock, exactly what these
    # gates exist to catch -- is a FAILURE, not a hang that blocks the deploy forever.
    _HTTP_PING_PROBE = (
        'if command -v curl >/dev/null 2>&1; then '
        'curl -s --max-time 5 -o /dev/null -w "%{http_code}" http://localhost:80/api/method/ping; '
        'else wget -q -T 5 -O /dev/null -S http://localhost:80/api/method/ping 2>&1 | '
        'awk "/HTTP\\//{print \\$2; exit}"; fi'
    )

    def _container_health(self, container_id: str, retries: int | None = None, interval: int = 2) -> bool:
        """Poll ``/api/method/ping`` inside ``container_id`` (curl or wget) until the startup
        budget runs out."""
        retries = self._startup_retries(interval) if retries is None else retries
        for i in range(retries):
            try:
                out = self._raw_docker(
                    "exec",
                    container_id,
                    "sh",
                    "-c",
                    self._HTTP_PING_PROBE,
                    expected_failure=True,
                    # curl's `--max-time 5` / wget's `-T 5` inside `_HTTP_PING_PROBE` bounds the
                    # probe itself; this bounds the raw `docker exec` carrying it, since it
                    # bypasses `compose.exec`'s own chokepoint entirely.
                    timeout=EXEC_PROBE_TIMEOUT_SECONDS,
                )
                code = "".join(out.stdout).strip().split()[-1] if out.stdout else ""
                if code in ("200", "404", "503"):
                    return True
            except Exception as e:
                self.logger.debug(f"container health {container_id[:12]} attempt {i + 1}: {e}")
            time.sleep(interval)
        return False

    # app-nginx runs under supervisord as non-root, so `/run/nginx.pid` is never written and
    # `nginx -s reload` fails. Find the master via /proc (no `ps` in the image) and SIGHUP it
    # to re-parse config and re-resolve the static `upstream frappe:80`. Match on
    # /proc/PID/comm == "nginx", NOT cmdline: this script's own `sh -c` argv would otherwise
    # match and HUP itself. The master is the nginx process whose parent is not nginx.
    _NGINX_HUP = (
        'for p in /proc/[0-9]*; do '
        '[ "$(cat "$p/comm" 2>/dev/null)" = "nginx" ] || continue; '
        'pp=$(awk "/^PPid:/{print \\$2}" "$p/status" 2>/dev/null); '
        '[ "$(cat "/proc/$pp/comm" 2>/dev/null)" = "nginx" ] && continue; '
        'kill -HUP "${p#/proc/}" && exit 0; done; '
        'nginx -s reload'
    )

    def _reload_nginx(self, container_id: str) -> None:
        """Graceful SIGHUP reload so the surviving app-nginx re-resolves the static
        ``server frappe:80`` upstream (drops the drained replica, keeps the new)."""
        try:
            self._raw_docker("exec", container_id, "sh", "-c", self._NGINX_HUP)
        except Exception as e:
            # A failed HUP leaves nginx resolving the DRAINED replica, so requests hang against a
            # container that is going away. Warned, not merely logged: this one is live traffic.
            self.output.warning(
                f"Could not reload nginx in {container_id} ({e}); it may still be routing to the "
                "replaced container. Restart the bench if requests hang."
            )

    def _nginx_still_running(self, container_id: str) -> bool:
        """Whether ``container_id`` is still up. An inspect failure (already removed, or never
        existed) reads as NOT running."""
        try:
            out = self._raw_docker("inspect", "--format", "{{.State.Running}}", container_id)
            return any(ln.strip() == "true" for ln in out.stdout)
        except Exception:
            return False

    def _retire_old_nginx(self, container_id: str) -> None:
        """`docker stop -t NGINX_QUIT_GRACE`: the replica's own entrypoint traps SIGTERM into a
        graceful `nginx -s quit; wait`, so this one command both performs the graceful shutdown
        and bounds it with a SIGKILL. It MUST NOT be preceded by a separate exec'd quit: that
        exits the container on its own, which the restart policy reads as a crash and instantly
        revives (`die` then `start`), serving again for this whole grace a second time before
        `docker stop` -- never a restart trigger -- actually lands."""
        try:
            self._raw_docker("stop", "-t", str(int(NGINX_QUIT_GRACE)), container_id)
        except Exception as e:
            self.logger.debug(f"could not stop {container_id}: {e}")

    def _container_ip(self, container_id: str, network: str = DEFAULT_NETWORK_NAME) -> str | None:
        """``container_id``'s address on ``network``, or None once it is no longer attached."""
        return container_network_ip(self.docker, container_id, network)

    def _wait_for_proxy_ip(self, ip: str, present: bool, deadline: float = PROXY_CONFIRM_DEADLINE) -> bool:
        """Block until the front proxy's rendered config lists (``present=True``) or drops
        (``present=False``) ``ip`` as a LIVE member of ``self.site``'s OWN upstream block, up to
        ``deadline`` seconds. False means it never confirmed the transition -- callers must
        fail, not proceed as if the proxy had already caught up. Scoped to ``self.site``, not a
        whole-file search: `fm_nginx-proxy` is SHARED across every bench it fronts, so an
        unscoped ``ip in config_text`` can be satisfied by an entirely different bench's live
        address, or by ``ip`` merely being a prefix of some OTHER member's."""
        return wait_for_proxy_upstream_ip(self.site, ip, present, deadline)

    def _require_proxy_confirmed(self, confirmed: bool, msg: str) -> None:
        """Raise ``DeployError(msg)`` unless ``confirmed`` -- keeps the raise itself out of
        `_rolling_swap`'s own try block (ruff TRY301)."""
        if not confirmed:
            raise DeployError(msg)

    def _settle_proxy_upstream(self, cycle: int) -> None:
        """``cycle`` requests through the front proxy itself -- the same shape as
        `_settle_frappe_upstream` below, one layer up. `fm_nginx-proxy` is jwilder's stock
        image: there is no fm template under it to add a shared `zone` to, so each of its
        worker processes tracks passive health on its own. The rendered config confirming an
        IP present or absent only proves docker-gen wrote that file; it says nothing about
        whether every worker has reloaded onto it yet. Called both ways: right after the new
        replica is confirmed present, to prove it is actually reachable THROUGH the proxy
        rather than merely named by it; and right after the old replica is confirmed absent
        but before it is torn down, so a worker still on stale config meets a fast refusal
        (the old replica has already been `docker stop`ped) and marks it down itself -- instead
        of later routing a live request to a container that is simply gone."""
        for _ in range(max(cycle, 1)):
            try:
                self._raw_docker(
                    "exec",
                    DEFAULT_PROXY_NAME,
                    "sh",
                    "-c",
                    f'curl -s --max-time 5 -o /dev/null -w "%{{http_code}}" -H "Host: {self.site}" http://127.0.0.1/',
                    expected_failure=True,
                    timeout=EXEC_PROBE_TIMEOUT_SECONDS,
                )
            except Exception as e:
                self.logger.debug(f"front-proxy settle probe for {self.site}: {e}")

    def _stop(self, container_id: str) -> None:
        """Only ever called on a FRAPPE replica (`_stop_rm`'s abort-rollback path, and the two
        old-replica retirements below) -- never nginx, which has its own `_retire_old_nginx`.

        `docker stop`'s plain SIGTERM reaches supervisord through this container's own
        entrypoint, which forwards it and waits -- giving supervisord's OWN graceful exit time
        to run. That exit calls `cleanup()` (supervisor/options.py), which unconditionally
        unlinks whatever CURRENTLY sits at its configured socket path -- `/fm-sockets/frappe.sock`,
        shared by every replica of this service (see `_drain_frappe`'s docstring). By the time
        this runs, the NEW replica's own entrypoint has already `rm -rf`'d and rebound that same
        path (last-writer-wins), so the file supervisord unlinks on ITS way out is the SURVIVING
        replica's live socket, not this (old, doomed) one's -- confirmed against a real rolling
        switch: every `supervisorctl` against the renamed-canonical container then reports
        "no such file" forever, since nothing recreates it until that container's own next
        restart. `docker kill` alone does not fix this: Docker treats a killed container as a
        crash and its restart policy immediately revives it (`_retire_old_nginx`'s own comment
        warns of exactly this for a replica that exits any way OTHER than through `docker stop`).
        `docker stop --signal SIGKILL` is the one combination that is BOTH tracked as a manual,
        policy-suppressing stop AND delivers an uncatchable kill -- supervisord's Python signal
        handler, and so its `cleanup()` unlink, never runs. Gunicorn's own graceful draining is
        unaffected: `_drain_frappe` already signals it directly, moments before this is reached,
        bypassing supervisord entirely for exactly the same "shared control socket" reason.
        """
        try:
            self._raw_docker("stop", "--signal", "SIGKILL", container_id)
        except Exception as e:
            self.logger.debug(f"could not stop {container_id}: {e}")

    def _drain_frappe(self, container_id: str) -> None:
        """Close the OLD frappe replica's listening socket directly, while its container (and
        IP) stay on the network: a request that still reaches this IP through app-nginx's
        cached DNS resolution is REFUSED, not black-holed. NOT `supervisorctl` -- replicas of a
        scaled service share one `/fm-sockets/frappe.sock` control socket (the entrypoint
        `rm -rf`s and re-binds it on start; see `render_image_compose`'s rolling comment for
        "last-writer-wins"), so once the NEW replica's entrypoint has run, a `supervisorctl
        stop` exec'd into THIS (old) container id is delivered over that shared socket to the
        NEW replica's supervisord -- draining the one just brought up, not the one being
        retired. `fuser` acts on port 80 inside this container's own network namespace, which
        nothing else shares."""
        try:
            self._raw_docker("exec", "-u", "frappe", container_id, "fuser", "-k", "-TERM", "80/tcp")
        except Exception as e:
            self.logger.debug(f"could not drain frappe in {container_id}: {e}")

    def _settle_frappe_upstream(self, container_id: str, cycle: int) -> None:
        """``cycle`` requests through the surviving app-nginx, issued right after draining the
        OLD frappe replica(s) but BEFORE any of them are torn down. With exactly ``cycle``
        replicas (old + new) in its `frappe-site` upstream, nginx's own round-robin visits each
        one at least once per full cycle, so every drained (refusing) replica fails FAST and
        the nginx template's own passive check (`fail_timeout=120`) marks it down for 120s --
        comfortably longer than the stop+rm that follows takes. A reload cannot do this job
        instead: DNS for a still-attached container returns it either way, so reloading before
        removal re-resolves to the SAME set and proves nothing. This is what holds the
        invariant without a pollable file: make nginx stop listing the replica as live BEFORE
        it goes away, not merely tell nginx about it after."""
        for _ in range(max(cycle, 1)):
            try:
                self._raw_docker("exec", container_id, "sh", "-c", self._HTTP_PING_PROBE)
            except Exception as e:
                self.logger.debug(f"frappe upstream settle probe via {container_id[:12]}: {e}")

    def _rm(self, container_id: str) -> bool:
        # `docker rm -f` is idempotent since 20.10: it exits 0 for a name that does not exist.
        # Taking that as success made the drain line count replicas it never removed, so the
        # container is confirmed present first and the count means what it says.
        try:
            self._raw_docker("inspect", "--format", "{{.Id}}", container_id)
        except Exception:
            self.logger.debug(f"not removing {container_id}: no such container")
            return False

        try:
            self._raw_docker("rm", "-f", container_id)
        except Exception as e:
            # Leaves a stray container holding the old image, which is also why a later prune
            # finds that image still referenced.
            self.logger.debug(f"could not remove {container_id}: {e}")
            return False
        else:
            return True

    def _stop_rm(self, container_id: str, drain: float = 3.0) -> None:
        self._stop(container_id)
        if drain:
            time.sleep(drain)
        self._rm(container_id)

    def _rename(self, container_id: str, name: str) -> bool:
        # A canonical container may still exist if a prior deploy was interrupted.
        try:
            self._raw_docker("rename", container_id, name)
        except Exception as e:
            # The canonical name is how fm finds this container afterwards, so a failed rename
            # makes a running bench read as down -- and the deploy audit rated this warn for
            # that reason, against `file` for its siblings above.
            self.output.warning(
                f"Could not rename {container_id} to {name} ({e}); fmx may report this bench as down "
                "even though it is serving."
            )
            return False
        else:
            return True

    def _abort_rolling(
        self,
        web: list[str],
        old_ids: dict[str, list[str]],
        old_image: str | None,
        old_nginx_image: str | None,
        snaps: dict[Path, bytes],
    ) -> None:
        """OLD is still serving (unhealthy new replica, a scale failure, a proxy-add timeout, or
        a Ctrl-C before old started retiring): tear down the new replicas and restore the
        pre-deploy (old-image) compose. Zero downtime even on a failed rolling deploy."""
        self.output.warning("Rolling: swap failed before old left; keeping old, tearing down new replicas")
        for svc in web:
            nid = self._new_container_id(svc, old_ids[svc])
            if nid:
                self._stop_rm(nid, drain=0)
        self._restore_compose(snaps)
        # Unconditional, including when old_image is None (no prior deployment to revert to):
        # `_pin_workers` records the revert (or its absence) onto `in_progress.worker_image`
        # either way, so a bring-up re-pin afterwards cannot still think this attempt's NEW
        # image is what the workers should run.
        self._pin_workers(old_image, old_nginx_image)

    def _finish_rolling_after_old_retired(
        self,
        old_ids: dict[str, list[str]],
        new_frappe: str,
        new_nginx: str,
        canonical: dict[str, str],
        new_image: str,
        new_nginx_image: str,
    ) -> None:
        """OLD was already told to stop serving when the swap broke on something after that (a
        Ctrl-C, a docker failure retiring or removing a replica): it cannot resume, so unwind FORWARD
        instead of back onto it. Finish retiring whatever OLD replicas are still around and land
        on the NEW ones. Every call below already swallows its own failures, so this never
        raises; the caller re-raises the ORIGINAL failure once this returns.

        The bench now actually runs ``new_image``, so ``deployments.current`` is updated to
        match it here -- the same ``_record(new_image, "halted", ...)`` the health-gate halt
        path takes -- UNLESS a schema migration is still mid-flight (``_schema_moved()``): that
        case parks instead, and parking's own contract is that ``current`` keeps naming the OLD
        image while ``in_progress`` names the target, which ``_record`` would overwrite.
        """
        for cid in old_ids["nginx"]:
            self._retire_old_nginx(cid)
        self._settle_proxy_upstream(cycle=len(old_ids["nginx"]) + 1)
        for cid in old_ids["nginx"]:
            self._rm(cid)
        for cid in old_ids["frappe"]:
            self._drain_frappe(cid)
        if old_ids["frappe"]:
            self._settle_frappe_upstream(new_nginx, cycle=len(old_ids["frappe"]) + 1)
        for cid in old_ids["frappe"]:
            self._stop(cid)
            self._rm(cid)
        self._reload_nginx(new_nginx)
        self._rename(new_frappe, canonical["frappe"])
        self._rename(new_nginx, canonical["nginx"])
        self.docker_ops.render_image_compose(new_image, new_nginx_image, rolling=False)
        if not self._schema_moved():
            try:
                self._record(new_image, "halted", nginx_image=new_nginx_image)
            except Exception as e:
                # Never let a recording failure replace the ORIGINAL swap failure the caller is
                # about to re-raise.
                self.output.warning(f"Could not record the forced switch to {new_image}: {e}")

    def _rolling_swap(
        self,
        new_image: str,
        new_nginx_image: str,
        old_image: str | None,
        old_nginx_image: str | None,
        snaps: dict[Path, bytes],
    ) -> None:
        """Rolling web swap: run new + old web replicas concurrently, drain old
        before removing it, then reduce to the new replica -- minimises dropped
        requests for a no-migrate deploy (about one per swap under continuous
        load, rather than eliminating them: the shared proxy's own config
        reload lags the swap by a window this process does not control), down
        from the recreate-swap's full blip. Recreate-swap stays the
        migrate/fallback path.

        Scale target = BOTH web tiers (frappe gunicorn + nginx). The global
        jwilder/nginx-proxy routes to app-nginx (VIRTUAL_HOST) which in turn
        proxies to frappe; scaling only one tier would drop the other during its
        recreate. Frappe is scaled first so the new app-nginx (added next)
        resolves both frappe replicas. CAVEAT: during the overlap a request may
        cross version tiers (new-nginx -> old-frappe or vice-versa); for a plain
        code+assets deploy against one shared DB that crossing still succeeds --
        it is a skew, not a failure -- a client may momentarily get old assets
        with new code or vice-versa. Eligibility (no migrate / additive)
        guarantees both code versions are DB-compatible, so the skew cannot 500.

        Every failure from here on lands in one of two clean states, decided by whether OLD is
        still alive: `_abort_rolling` while it is, `_finish_rolling_after_old_retired` once it
        is not -- never a half-rolling compose with no container_name."""
        services = self.compose.get_services_list()
        web = [s for s in ("frappe", "nginx") if s in services]
        canonical = self.compose.get_container_names()
        # A replica that crashed on start in an earlier attempt is still on disk, stopped; `--no-recreate`
        # would start that same dead container as the "new" replica on every retry. `rm` only takes stopped ones.
        for svc in web:
            try:
                self._raw_compose("rm", "-f", svc)
            except DockerException as e:
                self.output.warning(f"Could not clear stopped {svc} replicas: {e}")
        old_ids = {svc: self._compose_ps_ids(svc) for svc in web}

        # Steps 1-3 run while the OLD replicas are still serving: any failure (unhealthy new
        # replica, a `compose --scale` failure, OR a Ctrl-C) unwinds via `_abort_rolling`, since
        # leaving a rolling-render compose (no `container_name`) in place would make
        # `get_container_names()` stop matching and fm would read the bench as down. Caught as
        # BaseException, not Exception: KeyboardInterrupt derives from BaseException, and an
        # interrupt here must unwind exactly like any other failure, not strand two replicas up.
        try:
            # Re-render the compose without container_name on the web tiers so `compose --scale`
            # is accepted, and pin workers to the new image.
            self.output.change_head("Rolling: rendering scalable image compose")
            self.docker_ops.render_image_compose(new_image, new_nginx_image, rolling=True)
            pinned = self._pin_workers(new_image, new_nginx_image)
            pinned_note = f", pinned {', '.join(pinned)}" if pinned else ""
            self.output.print(f"Rolling: rendered scalable compose for {new_image}{pinned_note}")

            # Add the new frappe replica alongside the old (old keeps serving).
            self.output.change_head("Rolling: starting new frappe replica")
            self._scale({"frappe": 2})
            new_frappe = self._new_container_id("frappe", old_ids["frappe"])
            if not new_frappe or not self._container_health(new_frappe):
                raise DeployError("new frappe replica failed health check; kept old, no swap")
            self.output.print(f"Rolling: new frappe replica {new_frappe[:12]} healthy on {new_image}")

            # Add the new nginx replica (now resolves both frappe replicas).
            self.output.change_head("Rolling: starting new nginx replica")
            self._scale({"frappe": 2, "nginx": 2})
            new_nginx = self._new_container_id("nginx", old_ids["nginx"])
            if not new_nginx or not self._container_health(new_nginx):
                raise DeployError("new nginx replica failed health check; kept old, no swap")
            self.output.print(f"Rolling: new nginx replica {new_nginx[:12]} healthy on {new_nginx_image}")
        except BaseException:
            self._abort_rolling(web, old_ids, old_image, old_nginx_image, snaps)
            raise

        # `old_retiring` flips once OLD is told to stop serving (first `_retire_old_nginx` below):
        # past that point it cannot resume, so a later failure or Ctrl-C must finish FORWARD onto
        # the new replicas (`_finish_rolling_after_old_retired`) instead of trying to restore OLD.
        old_retiring = False
        try:
            # Wait for the front proxy (jwilder/nginx-proxy, container `fm_nginx-proxy`) to actually
            # list the new nginx replica before touching the old one. Its docker-gen does not react
            # to container health, only to add/remove/(dis)connect/die, on a 100-500ms debounce --
            # polled here instead of slept through, so a slow host fails loudly instead of racing
            # the old replica's removal below.
            self.output.change_head("Rolling: waiting for the front proxy to add the new nginx replica")
            new_nginx_ip = self._container_ip(new_nginx)
            self._require_proxy_confirmed(
                bool(new_nginx_ip) and self._wait_for_proxy_ip(new_nginx_ip, present=True),
                f"front proxy never listed the new nginx replica {new_nginx[:12]} "
                f"({new_nginx_ip or 'no IP on ' + DEFAULT_NETWORK_NAME}) within "
                f"{PROXY_CONFIRM_DEADLINE}s; aborting before touching the old replica",
            )
            # The file proves docker-gen wrote the new replica in; it does not prove any worker has
            # actually reloaded onto it, let alone that the new replica is reachable from the
            # proxy's bridge yet -- an add can lose this race the same way a removal can, routing a
            # real client to an address docker-gen named before it was ready. Old is still around
            # as a fallback, so this is the SAFE place to make every worker's first attempt at the
            # new replica: a failure here auto-retries to old and is invisible; after old is retired
            # below, the same failure would not be.
            self._settle_proxy_upstream(cycle=len(old_ids["nginx"]) + 1)

            # Retire OLD nginx replicas while STILL attached to the front proxy's network:
            # `docker stop` SIGTERMs the entrypoint's own `nginx -s quit; wait` trap, so the
            # listener closes immediately -- not `docker network disconnect`, which was tried
            # here before and is WRONG: a connection still routed to this IP during docker-gen's
            # debounce gets REFUSED (retried by nginx's `proxy_next_upstream error` against the
            # surviving replica), where `network disconnect` instead yanks the IP off the bridge
            # with no RST, so that same connection just times out in connect(). `_retire_old_nginx`
            # is exactly that `docker stop`, bounded by `NGINX_QUIT_GRACE` before Docker SIGKILLs
            # it -- it must NOT also exec a quit first: a replica that exits on its own instead of
            # via `docker stop` reads to Docker as a crash and the restart policy immediately
            # revives it. It MUST actually be stopped once that returns: `_nginx_still_running` is
            # checked here and still hard-fails the swap if it is not -- a replica that may still
            # be serving is not something any wait below gets to paper over. Only once it is
            # confirmed stopped does a request still routed to its stale IP hit a closed port,
            # the same refusal nginx already retries against the survivor -- `_wait_for_proxy_ip`
            # below (`PROXY_DROP_DEADLINE`) is then one more confirmation to log, not a gate: a
            # miss only means the proxy itself has not noticed yet, so it warns and the swap
            # still proceeds into settle/`_rm`, measured clean at 148,033 requests under load.
            self.output.change_head("Rolling: retiring old nginx replica(s)")
            old_retiring = True
            for cid in old_ids["nginx"]:
                old_nginx_ip = self._container_ip(cid)
                self._retire_old_nginx(cid)
                self._require_proxy_confirmed(
                    not self._nginx_still_running(cid),
                    f"old nginx replica {cid[:12]} ({old_nginx_ip}) is still running after being "
                    "stopped; refusing to continue while it may still be serving",
                )
                if old_nginx_ip and not self._wait_for_proxy_ip(
                    old_nginx_ip, present=False, deadline=PROXY_DROP_DEADLINE
                ):
                    self.output.warning(
                        f"The front proxy still lists the old nginx replica {old_nginx_ip} "
                        f"{PROXY_DROP_DEADLINE:.0f}s after it stopped; it retries requests to the "
                        "new one, continuing"
                    )
            # Same gap, other direction: the file dropping old's IP proves docker-gen wrote THAT
            # file, not that every worker reloaded onto it. Old is merely stopped here, not yet
            # -- a worker still serving stale config gets a fast refusal routing to it and marks it
            # down itself (jwilder's default `fail_timeout`), closing the race in every worker that
            # handles one of these before `_rm` turns that same refusal into a silent hang.
            self._settle_proxy_upstream(cycle=len(old_ids["nginx"]) + 1)
            removed = sum(1 for cid in old_ids["nginx"] if self._rm(cid))

            # Retire OLD frappe replicas. `frappe-site:80` is a Docker DNS name app-nginx resolves
            # once at config load, with no file to poll for "no longer cached" the way the front
            # proxy's vhost config is polled above -- and a reload issued before removal cannot
            # substitute: the old container is still attached, so DNS still returns it, proving
            # nothing. What DOES make removal safe is the nginx template's own `fail_timeout=120`
            # passive check: draining first closes the listening socket while the container stays
            # attached, so a routed connection is refused FAST, not black-holed; `_settle_frappe_
            # upstream` then forces one full round-robin cycle through app-nginx's own upstream,
            # which is what turns that fast refusal into nginx marking the replica down for 120s --
            # comfortably longer than the stop+rm below takes. Only then is the container torn
            # down; a final reload re-resolves to just the survivor so nothing waits out the 120s.
            for cid in old_ids["frappe"]:
                self._drain_frappe(cid)
            self._settle_frappe_upstream(new_nginx, cycle=len(old_ids["frappe"]) + 1)
            for cid in old_ids["frappe"]:
                self._stop(cid)
            removed += sum(1 for cid in old_ids["frappe"] if self._rm(cid))
            self._reload_nginx(new_nginx)
            if removed:
                self.output.print(f"Rolling: drained {removed} old web replica(s) before removing them")
                self.output.warning(
                    "Rolling swaps minimise the request-drop window during hand-over, they do not close "
                    "it (about one request per swap under continuous load, from a gap the shared proxy's "
                    "own config reload needs time to catch up on). For zero request loss, use "
                    "--no-rolling with a maintenance window."
                )

            # Survivors are compose replica #2; rename to the canonical names and re-render the
            # canonical (container_name-bearing) compose WITHOUT a `compose up`, so
            # get_container_names() keeps matching and no recreate (no blip) happens.
            self.output.change_head("Rolling: restoring canonical container names")
            renamed = []
            if self._rename(new_frappe, canonical["frappe"]):
                renamed.append(canonical["frappe"])
            if self._rename(new_nginx, canonical["nginx"]):
                renamed.append(canonical["nginx"])
            self.docker_ops.render_image_compose(new_image, new_nginx_image, rolling=False)
            if renamed:
                self.output.print(f"Rolling: restored canonical names {', '.join(renamed)}")
        except BaseException:
            if old_retiring:
                self.output.warning(f"Rolling: swap failed after old left; keeping new, bench is now on {new_image}")
                self._finish_rolling_after_old_retired(
                    old_ids, new_frappe, new_nginx, canonical, new_image, new_nginx_image
                )
            else:
                self._abort_rolling(web, old_ids, old_image, old_nginx_image, snaps)
            raise

        # Bring the non-web code tiers (socketio, schedule) + workers to the new image. These are
        # out of the /api HTTP path, so a brief socketio reconnect is acceptable -- but failing to
        # come up at all must not vanish: swallowing this (measured on alok) left both containers
        # ABSENT after a name conflict, nothing short of the site's own 502s to notice. One compose
        # call per service, not combined, so a conflict on one cannot also corrupt the other's
        # recreate (both came back half-created under docker's own mangled names when they shared
        # one call); the raised error names which service it was.
        for svc in ("socketio", "schedule"):
            try:
                self._raw_compose("up", "-d", "--pull", "never", svc)
            except Exception as e:
                raise BackgroundTierSwapError(f"{svc} failed to come up on {new_image}: {e}") from e
        self._up_workers()

    def _worker_services(self):
        """Return ``(compose_file_manager, docker_client, service_list)`` for the
        workers compose, or ``None`` when the bench has no workers compose."""
        try:
            workers = self.bench.workers
            if not workers.compose_path.exists():
                return None
            cfm = workers.compose_file_manager
            svcs = cfm.get_services_list()
        except Exception as e:
            self.logger.debug(f"workers compose unavailable: {e}")
            return None
        if not svcs:
            return None
        return cfm, workers.docker_client, svcs

    def _pin_workers(self, deploy_image: str | None, deploy_nginx_image: str | None) -> list[str]:
        # Outside a park (no `in_progress` open) `_set_worker_pin_target` below no-ops, so
        # whatever is passed here is ignored in favour of `deployments.current` -- safe only
        # because every caller without an open park already passes CURRENT's own pin
        # (`rolling_restart` resolves its image straight off `_current_deployed_image()`); a
        # future caller passing something else while no park is open would be silently
        # overridden, not honoured.
        self._set_worker_pin_target(deploy_image, deploy_nginx_image)
        return pin_workers_to_current_deployment(self.bench.workers)

    def _up_workers(self) -> None:
        info = self._worker_services()
        if not info:
            return
        _cfm, dc, _svcs = info
        dc.compose.up(services=[], detach=True, pull="never", wait=True, stream=False)


    def _snapshot_compose(self) -> dict[Path, bytes]:
        snaps: dict[Path, bytes] = {}
        for p in (self.compose.compose_path, self.bench.workers.compose_path):
            if p and Path(p).exists():
                snaps[Path(p)] = Path(p).read_bytes()
        return snaps

    def _restore_compose(self, snaps: dict[Path, bytes]) -> None:
        for p, data in snaps.items():
            p.write_bytes(data)
        self.compose.reload()

    def _external_db(self, site: str) -> DatabaseConfig | None:
        """That site's external database entry, or None for the mariadb container.

        Per site, not per bench: one bench can serve a site on mariadb and another on an
        external server, so this cannot be resolved once and reused.
        """
        return self.config.get_database_config(site)

    def _db_manager(self, site: str) -> tuple[DatabaseServiceManager, str | None]:
        """The client for `site`'s OWN schema: `PostgresManager` when the site's engine is
        postgres, `MariaDBManager` otherwise -- the same per-engine dispatch
        `Services.database_manager_for` uses for fm's own servers, applied here per SITE
        because one bench can serve a mariadb site and a postgres site side by side.
        """
        db_info = DatabaseServerServiceInfo.import_from_bench(
            site_name=site,
            bench_path=self.bench_path,
            raise_exception=False,
        )
        db_name = db_info.name or self.config.db_name
        external = self._external_db(site)
        if self.config.get_database(site).type is DatabaseEngine.postgres:
            manager: DatabaseServiceManager = PostgresManager(
                db_info,
                self.compose,
                self.docker,
                run_on_compose_service=FRAPPE_SERVICE,
                output_handler=self.output,
                # Same CA material `install_site_ca` writes regardless of engine; only read
                # back when one was actually installed, or a non-TLS external server would be
                # forced into PGSSLMODE=verify-full against a certificate that never existed.
                sslrootcert=db_tls.site_ca_container_path(site) if external and external.ca else None,
            )
        else:
            # MYSQL_HOME is the only way the client learns a CA: it reads <dir>/my.cnf.
            # None for mariadb, whose certificate an external CA would not describe.
            manager = MariaDBManager(
                db_info,
                self.compose,
                self.docker,
                run_on_compose_service=FRAPPE_SERVICE,
                output_handler=self.output,
                mysql_home=db_tls.site_mysql_home(site) if external else None,
            )
        return manager, db_name

    def _backup_all(self, backup_dir: Path) -> dict[str, Path]:
        """Dump EVERY site's schema into ``backup_dir``. Returns {site: host dump path}.

        Every site, because every site has its own schema and its own database: a bench-wide
        rollback that could only restore one of them would put the bench at two points in time.
        All the dumps describe the same instant ONLY when the caller's own maintenance page
        actually went up (or frappe was not running) -- `[switch].maintenance = never` keeps
        the site serving writes through this call, and nothing here can tell the two apart; the
        caller records which case applied (`_deploy_impl`'s own `dumps_quiesced`).

        A site whose dump could not be taken is absent from the mapping rather than mapped to
        None, so `if backups` and `len(backups)` mean what they look like. The caller compares
        the count against the site list to decide whether the set is complete.
        """
        backup_dir.mkdir(parents=True, exist_ok=True)
        sites_dir = host_bench_dir(self.bench_path) / "sites"

        # Config snapshots first: host-side copies that need no container.
        common = sites_dir / COMMON_SITE_CONFIG_FILE
        if common.exists():
            # Bench-wide, so copied once rather than per site.
            shutil.copy2(common, backup_dir / COMMON_SITE_CONFIG_FILE)
        for site in self.sites:
            src = sites_dir / site / "site_config.json"
            if src.exists():
                shutil.copy2(src, backup_dir / f"{site}__site_config.json")

        dumps: dict[str, Path] = {}
        for site in self.sites:
            dump = self._backup_site(site, backup_dir)
            if dump is not None:
                dumps[site] = dump
        return dumps

    def _backup_site(self, site: str, backup_dir: Path) -> Path | None:
        """One site's DB dump into ``backup_dir``, or None when skipped/unavailable."""
        manager, db_name = self._db_manager(site)
        if not db_name:
            self.output.warning(f"{site}: could not resolve DB name; skipping DB backup.")
            return None

        # Handed across the container boundary through the one directory BOTH runtimes mount,
        # which is why this is not `/workspace/.cache`: an image bench does not mount the
        # workspace, so a dump written there never reaches the host. Keyed by SITE, not a fixed
        # name: two sites dumping in the same run would otherwise race through one path, and a
        # failure mid-move would leave one site's rows filed under another site's dump.
        container_path, rel = container_transit_path(f"deploy-db-backup-{site}.sql")
        host_path = self.bench_path / "workspace" / rel
        try:
            manager.db_export(db_name, container_path)
        except (DockerException, DatabaseServiceException) as e:
            # The managers wrap a failed dump in DatabaseServiceDBExportFailed/NotFound, never a bare DockerException.
            self.output.warning(f"{site}: DB export failed; continuing without its DB backup: {e}")
            if self._external_db(site):
                self.output.warning(external_dump_tls_hint(site))
            return None
        final = backup_dir / f"db-{db_name}.sql"
        if host_path.exists():
            shutil.move(str(host_path), str(final))
            return final
        return None

    def _restore_db(self, site: str, db_dump: Path, *, requested: bool = False, confirmed: bool = False) -> None:
        """Import ``db_dump`` over ``site``'s live schema.

        ``requested`` marks the operator's own ``--restore-db``: an OLD dump
        landing on top of everything written since it was taken. That is the case
        that must never run unconfirmed, so it refuses when it cannot ask.
        The default is fm's insurance restore (``rollback_db``), where the dump is the one fm
        took minutes ago from this same database -- at the quiesced point ONLY when the page
        it was dumped under actually ran (``[switch].maintenance`` wasn't ``never``) or frappe
        was not running; otherwise the site kept writing through the dump, and the caller warns
        (see ``dumps_quiesced`` in ``_deploy_impl``/``rollback``) rather than this method
        claiming a guarantee it cannot see. A human who cannot be reached must not stand between
        a failed migrate and its recovery either way, so this path still warns and proceeds.

        ``confirmed`` is the ``--yes`` bypass: the operator answering the question
        before it is asked.
        """
        if not db_dump or not db_dump.exists():
            self.output.warning(f"{site}: no DB backup available to restore.")
            return
        manager, db_name = self._db_manager(site)
        if not db_name:
            self.output.warning(f"{site}: could not resolve DB name; skipping DB restore.")
            return
        self._confirm_restore(site, manager, db_name, db_dump, requested=requested, confirmed=confirmed)
        self.output.change_head(f"Restoring database backup for {site}")
        try:
            manager.db_import(db_name, db_dump, force=True)
        except Exception as e:
            if not self._external_db(site):
                raise
            raise DeployError(
                f"Restoring {db_dump} into {db_name} failed: {e}\n{external_dump_tls_hint(site)}",
            ) from e
        self.output.print(f"Restored {db_dump.name} into {site}")

    def _confirm_restore(
        self,
        site: str,
        manager: DatabaseServiceManager,
        schema: str,
        db_dump: Path,
        *,
        requested: bool = False,
        confirmed: bool = False,
    ) -> None:
        """Typed confirmation before a dump lands on a live schema.

        ``db_import(force=True)`` imports OVER the live schema, and a Frappe dump
        opens with ``DROP TABLE IF EXISTS`` per table, so this is the most
        destructive operation fm owns. ``--restore-db`` proves the operator meant
        that dump; it does not prove they meant this database, and that is the half
        that bites. The table count is read here and not carried over from an
        earlier phase, because a stale count is exactly the reassurance this guard
        must not give.

        Both databases are guarded. A schema on a server fm does not own is the
        louder case, but fm's own mariadb schema holds the same site, and "fm
        owns the container" is not a reason to drop its tables without asking:
        the operator loses the same data either way. The wording differs, the
        question does not.

        A ``bench restore`` typed by hand inside ``fm shell`` never reaches fm at
        all, and this guard makes no claim over it.
        """
        if confirmed:
            return

        endpoint = manager.database_server_info
        host = f"{endpoint.host}:{endpoint.port}"
        external = self._external_db(site) is not None
        owner = "a database fmx does not own" if external else "fmx's own mariadb container"

        def refuse(reason: str) -> RestoreNotConfirmed:
            return RestoreNotConfirmed(
                f"Restoring {db_dump} into schema '{schema}' on {host} was not confirmed: {reason} "
                "Nothing was imported.",
            )

        if not self.output.is_interactive():
            # No TTY, or --non-interactive: an explicit --restore-db has no safe unattended
            # reading since it replaces live data with an older dump, so refuse. fm's own
            # insurance restore keeps working -- refusing it would leave a failed migrate with no
            # recovery at all.
            if requested:
                raise refuse(
                    "there is no terminal to ask on. Re-run without --non-interactive, or pass --yes to accept "
                    "that the current database is replaced.",
                )
            self.output.warning(
                f"Non-interactive: importing {db_dump.name} over schema '{schema}' on {host} unconfirmed.",
            )
            return

        state = self._live_schema_state(site, manager, schema)
        if state is None:
            holds = "fmx could not read how many tables it holds right now"
        elif not state[0]:
            holds = "it does not exist on that server yet, so this import would create it"
        else:
            holds = f"it holds {state[1]} tables right now, every one of which the dump drops and recreates"

        self.output.warning(
            f"About to import {db_dump} into schema '{schema}' on {host}, {owner}: {holds}.",
        )
        try:
            answer = self.output.prompt_ask(prompt=f"Type the schema name '{schema}' to confirm this overwrite")
        except NonInteractiveError:
            # Output modes that cannot prompt even on a TTY (json, silent).
            if requested:
                raise refuse(
                    "this output mode cannot prompt. Pass --yes to accept that the database is replaced.",
                ) from None
            self.output.warning(f"This output mode cannot prompt: importing into '{schema}' on {host} unconfirmed.")
            return

        if answer.strip() != schema:
            raise refuse("the schema name was not typed.")

    def _live_schema_state(self, site: str, manager: DatabaseServiceManager, schema: str) -> tuple[bool, int] | None:
        """``(schema exists, table count)`` read from the server now, None if unreadable.

        Same query the create-time probe uses, run through the client the restore
        itself will use, so a TLS problem shows up here rather than mid-import.
        A count fm cannot read is reported as unknown: the confirmation still has
        to be typed, it just cannot quote a number.
        """
        sql = db_probe.schema_state_sql(schema)
        try:
            output = manager.db_run_query(shlex.quote(sql), capture_output=True)
        except Exception as e:
            self.output.warning(f"Could not count the tables in '{schema}': {e}")
            if self._external_db(site):
                self.output.warning(external_dump_tls_hint(site))
            return None
        for line in getattr(output, "stdout", None) or ():
            columns = line.split("\t")
            if len(columns) < 2:
                continue
            try:
                return columns[0].strip() not in {"0", ""}, int(columns[1].strip() or 0)
            except ValueError:
                continue
        return None

    def drain_workers(
        self,
        *,
        escape: str = "re-run with --no-drain to proceed and interrupt whatever the workers are doing.",
    ) -> bool:
        """Suspend RQ workers and wait for in-flight jobs.

        Args:
            escape: how THIS caller's operator gets past an unreachable queue, named in the
                `DrainQueueUnreachable` message below. Every caller of this gate now exposes
                `--no-drain`, including `fmx switch`, which names it alongside its own permanent
                escape (`[workers].drain = false`) since that key also disables the drain entirely.

        Returns True when it is safe to restart (fully drained, drain disabled,
        or frappe not running); False when the drain ran and timed out with
        workers still busy. Raises DrainUnavailable when the drain could not run
        at all -- that is not a timeout and callers must not report it as one."""
        if not (self.workers_config.drain and self._frappe_running()):
            return True
        timeout = self.workers_config.drain_timeout
        poll = self.workers_config.drain_poll
        self.output.change_head("Draining RQ workers", limit=f"{timeout}s")
        skip_stale = self.workers_config.skip_stale
        stale_timeout = self.workers_config.stale_timeout
        py = (
            "import sys; "
            "from fmx.rq_controller import control_rq_workers, ActionEnum, wait_for_rq_workers_suspended, "
            "get_rq_worker_status; "
            "control_rq_workers(ActionEnum.suspend); "
            f"ok = wait_for_rq_workers_suspended({timeout}, {poll}, "
            f"skip_stale={skip_stale}, stale_timeout={stale_timeout}); "
            "status = get_rq_worker_status() if ok else None; "
            "print(len(status['workers']) if status else 0); "
            "sys.exit(0 if ok else 3)"
        )
        try:
            # Strictly greater than `timeout` (the inner wait enforced by
            # `wait_for_rq_workers_suspended` itself): the margin covers startup and the final
            # status read around that wait, so a healthy drain finishing right at `drain_timeout`
            # is reported by the inner wait as busy/done, never killed by this outer wrapper first.
            result = self._exec_frappe(
                f'{FMX_PYTHON} -c "{py}"', exec_timeout=timeout + DRAIN_EXEC_TIMEOUT_MARGIN_SECONDS
            )
        except Exception as e:
            detail = _exec_error_text(e)
            # Checked BEFORE the exit status: fmx reports an unreachable queue on stderr but still
            # exits 3, the same status a real timeout uses. Checking exit status first would read
            # this as "workers still busy" and send the operator to raise a drain_timeout that
            # cannot reach an endpoint which is down. fm's own container and an external
            # `[redis].queue` both land here, since fmx drains whichever one
            # `common_site_config.json` names.
            if "Failed to connect to Redis" in detail or "'redis_queue' URL not found" in detail:
                # Extracts the clause naming the cause, not fmx's own traceback message ("Redis
                # connection unavailable (see above for details)"). stderr arrives joined into one
                # line, so this is a match rather than a line scan. Stops at the traceback, not at
                # the first full stop -- the host in the message can carry dots of its own
                # (`r.invalid.example`), which a sentence-shaped match would truncate into
                # nonsense.
                found = re.search(r"Failed to connect to Redis:.*?(?=\s*Traceback|$)", detail)
                cause = found.group(0).strip() if found else "the queue did not answer"
                raise DrainQueueUnreachable(
                    f"Cannot drain RQ workers: the queue at {self._queue_endpoint()} did not answer "
                    f"({cause}). No drain timeout can fix an endpoint fmx cannot reach, so nothing "
                    f"was changed. Bring that redis up, or {escape}"
                ) from e
            # Exit 3 is the wait above giving up: the drain ran, workers are still
            # busy, and callers treat it as the gate closing. Any other status
            # means the command never got as far as waiting.
            if getattr(getattr(e, "output", None), "exit_code", None) == 3:
                return False
            raise DrainUnavailable(
                f"Could not drain RQ workers: {FMX_PYTHON} failed to run in the frappe container "
                f"({detail}). The image may predate fmx -- 'fmx self update-images' "
                "installs one that supports draining."
            ) from e
        self.output.info(f"Workers idle, queue {self._queue_endpoint()} (waited up to {timeout}s)")
        drained = 0
        for line in getattr(result, "stdout", None) or []:
            text = line.strip() if isinstance(line, str) else ""
            if text.isdigit():
                drained = int(text)
        # A container can be `Up` with its `rq worker` process still importing frappe and
        # connecting to redis before `get_rq_worker_status()` ever sees it -- without this, a
        # drain run moments after `fmx start` reports "Drained 0 RQ worker(s)" indistinguishably
        # from an actually-empty queue.
        still_starting = max(0, self._running_worker_container_count() - drained)
        note = (
            f" ({pluralise('worker container', still_starting)} still starting, not yet registered)"
            if still_starting
            else ""
        )
        self.output.print(f"Drained {drained} RQ worker(s){note}")
        return True

    def _running_worker_container_count(self) -> int:
        """Worker containers docker reports as running right now, independent of RQ registration.

        Same statuses-filtered-by-container-name shape `bench_info.py`'s services card reads.
        0 on any docker error: a gap this can't measure is not worth aborting a drain that
        otherwise succeeded.
        """
        try:
            containers = self.bench.workers.compose_file_manager.get_container_names().values()
            all_statuses = self.bench.workers.docker_client.compose.get_all_services_status()
        except DockerException:
            return 0
        return sum(1 for status in all_statuses if status.get("Name") in containers and status.get("State") == "running")

    def _queue_endpoint(self) -> str:
        """The redis the workers' queue lives on, fm's own container or an external one."""
        from frappe_manager.utils.helpers import get_bench_connection_config, get_container_name_prefix

        redis_config = self.config.redis
        return get_bench_connection_config(
            get_container_name_prefix(self.bench.name),
            redis_config.cache if redis_config else None,
            redis_config.queue if redis_config else None,
        )["redis_queue"]

    def resume_workers(self) -> None:
        """Every switch unwind/finish/dismiss path shares this one choke point, so gating it
        here is enough: `[jobs].paused_at` is `fmx jobs pause`'s own hold, independent of
        whatever this switch suspended RQ for, and must survive every switch outcome untouched
        -- lifting it here would silently undo an operator's explicit pause with no trace."""
        if not self.workers_config.drain:
            return
        if self.config.jobs is not None and self.config.jobs.paused_at:
            return
        py = "from fmx.rq_controller import control_rq_workers, ActionEnum; control_rq_workers(ActionEnum.resume)"
        try:
            self._exec_frappe(f'{FMX_PYTHON} -c "{py}"')
        except Exception as e:
            self.output.warning(f"Could not resume RQ workers (continuing): {e}")

    def suspend_workers_now(self) -> None:
        """Set RQ's suspend flag without waiting for in-flight jobs. `drain_workers` combines the
        same suspend with a bounded wait; this is `fmx jobs pause --no-drain`'s path, which skips
        the wait but still must leave the flag set -- unlike a restart's `--no-drain`, nothing here
        kills a container to interrupt a job, so the flag is the only thing the command does.
        """
        if not self._frappe_running():
            return
        py = "from fmx.rq_controller import control_rq_workers, ActionEnum; control_rq_workers(ActionEnum.suspend)"
        try:
            self._exec_frappe(f'{FMX_PYTHON} -c "{py}"')
        except Exception as e:
            self.output.warning(f"Could not suspend RQ workers (continuing): {e}")

    def rq_already_suspended(self) -> bool:
        """Whether `rq:suspended` is set before THIS run's own `drain_workers` touches it -- a
        parked switch's hold, or an earlier leftover. Never raises: a probe that cannot run is not
        grounds to steal someone else's hold or to refuse the drain.
        """
        if not (self.workers_config.drain and self._frappe_running()):
            return False
        py = "from fmx.rq_controller import is_rq_suspended; import sys; sys.exit(0 if is_rq_suspended() else 1)"
        try:
            self._exec_frappe(f'{FMX_PYTHON} -c "{py}"')
        except Exception:
            return False
        else:
            return True

    def _unwind_maintenance(self) -> None:
        """Drop the maintenance 503 after an aborted deploy and resume RQ (`resume_workers` gates
        that on its own [jobs] record).

        Shared by both abort windows -- pre-swap and the swap itself -- because
        the damage is identical either side of the swap: an abort that leaves
        ``maintenance_mode`` at 1 has the surviving old stack serve 503 to every
        visitor while the CLI reports the old image was kept, and `drain_workers`
        suspends RQ through a PERSISTENT Redis key, so skipping the resume leaves
        the bench silently processing no background jobs at all -- no scheduled
        jobs, no emails, no backups -- with the site otherwise healthy and
        nothing on screen to say why. `resume_workers` is already a no-op when
        draining is disabled and swallows its own failures, so it is safe on
        every abort path.

        Calling `set_maintenance_mode(0)` when THIS run never turned it on (no migrate this
        attempt, and no park with its own ``maintenance_recorded`` being finished) would still
        force maintenance_mode/pause_scheduler to 0 and reload the web process -- clobbering an
        operator's own flag and bouncing dev's werkzeug for an abort that never raised the page.
        So this only calls it when THIS instance actually enabled it
        (``_maintenance_touched_this_run``) or the park being finished already recorded it.
        """
        ip = self._in_progress()
        if (
            self._maintenance_touched_this_run or (ip is not None and ip.maintenance_recorded)
        ) and self._frappe_running():
            try:
                self.set_maintenance_mode(0)
            except Exception as e:
                # Suppressed, the site stays in Frappe's maintenance mode after a deploy the
                # operator was told succeeded, and nothing anywhere names the cause. This is
                # Frappe's own flag, NOT fm's nginx 503 block, so `fm maintenance disable` does
                # not clear it -- see set_maintenance_mode's docstring.
                self.output.warning(
                    f"Could not clear Frappe's maintenance_mode for {self.site} ({e}); the site will refuse "
                    f"requests until it is unset. Run: fmx shell {self.bench.name} -c "
                    f"'bench --site {self.site} set-config -g maintenance_mode 0'"
                )
        self.resume_workers()

    def _refresh_apps_txt(self, image: str) -> None:
        """Copy `sites/apps.txt` out of `image` onto the host, the same way `fmx create`
        seeds it (bench_orchestrator.py). Migrate and `_install_new_apps` both read the HOST
        file, bind-mounted into every container; a switch never refreshed it, so a bake that
        added an app left the old list in place forever -- `bench migrate`/`install-app` both
        refuse with "not in apps.txt" no matter how many times the switch retries.
        """
        apps_txt = host_bench_dir(self.bench_path) / "sites" / "apps.txt"
        try:
            host_run_cp(image, f"{CONTAINER_SITES_DIR}/apps.txt", str(apps_txt), self.docker)
        except Exception as e:
            self.output.warning(f"Could not refresh sites/apps.txt from {image} (continuing): {e}")

    def _site_installed_apps(self, site: str) -> set[str]:
        """App names installed on ``site``, parsed from ``bench list-apps``.

        Asked per site rather than read from config, which is why no per-site apps record is
        needed: apps are installed per schema, and the site itself is the only authority on
        which ones it has.

        Returns an empty set when listing fails; callers must treat a set that
        lacks the always-present ``frappe`` app as unreliable (see
        :meth:`_install_new_apps`)."""
        try:
            result = self._exec_frappe(f"{BENCH_BIN} --site {site} list-apps")
        except Exception as e:
            self.output.warning(f"{site}: could not list installed apps: {e}")
            return set()
        return _parse_app_names(getattr(result, "stdout", None))

    def _image_baked_apps(self) -> list[str]:
        """App names carried by the image the new container is running.

        The baked set has to come from the IMAGE, never from bench config.
        ``config.apps_list`` is filled in memory during a bake and deliberately
        never persisted to ``bench_config.toml`` (see
        ``BakeManager._derive_apps_list``), so a separate ``fm switch`` process
        always reads it back empty. In image runtime ``apps/`` is image content:
        the data binds cover only ``sites/<site>``, ``common_site_config.json``,
        ``apps.txt``, ``logs`` and ``config`` (``compose_shape.data_binds``), so
        listing it inside the new container is the image answering for itself.

        Returns an empty list when the listing fails, which the caller treats as
        "nothing to reconcile" rather than guessing at the contents.
        """
        try:
            result = self._exec_frappe(f"ls -1 {CONTAINER_BENCH_DIR}/apps")
        except Exception as e:
            self.output.warning(f"Could not list apps baked into the image: {e}")
            return []
        return sorted(_parse_app_names(getattr(result, "stdout", None)))

    def _install_new_apps(self) -> None:
        """Install apps present in the image but not yet on each site (``[switch].install_apps``).

        Runs in the new container during finalize (under maintenance when
        migrating), so the container is already the new image and can be asked
        what it carries. Defensive on both sides: an unreadable image listing
        reconciles nothing, and the installed set must contain the always-present
        ``frappe`` app or it is treated as unreliable, so a parse failure skips
        rather than blindly reinstalling every app.

        Per site, and the difference is not cosmetic: sites of one bench can carry different
        apps (`fm create BENCH/SITE --apps`), so the set to install is computed against each
        site's own `bench list-apps` rather than once for the bench.
        """
        if not self.switch_config.install_apps:
            return
        wanted = self._image_baked_apps()
        if not wanted:
            return
        for site in self.sites:
            installed = self._site_installed_apps(site)
            if "frappe" not in installed:
                self.output.warning(
                    f"{site}: skipping new-app install: could not reliably read installed apps "
                    "(no 'frappe' in `bench list-apps` output).",
                )
                continue
            new = _new_apps(wanted, installed)
            if not new:
                continue
            self.output.change_head(f"Installing new app(s) on {site}: {', '.join(new)}")
            for app in new:
                try:
                    self._exec_frappe(f"{BENCH_BIN} --site {site} install-app {app}")
                    self.output.effect(f"Installed app '{app}' on {site}")
                except Exception as e:
                    raise DeployError(f"Failed to install new app '{app}' on {site} during finalize: {e}") from e

    def _apply_config_merges(self) -> None:
        """Merge ``[deploy].common_site_config`` / ``site_config`` keys into the
        bench's ``common_site_config.json`` and EVERY site's ``site_config.json``.

        Both files are host-mounted data, so the new container picks up the merge
        immediately (clear-cache follows in finalize). ``save_dict_to_file``
        merges, so unrelated keys are preserved.

        Every site, because these keys are part of the deploy: applying them to one site and
        not another would leave the bench running one image under two configurations."""
        common = self.switch_config.common_site_config
        site_keys = self.switch_config.site_config
        if common:
            self.output.change_head("Merging common_site_config keys")
            self.bench.set_common_bench_config(common)
            blocks.fact(self.output, "Merged common_site_config keys", ", ".join(common))
        if site_keys:
            for site in self.sites:
                self.output.change_head(f"Merging site_config keys into {site}")
                self.bench.set_bench_site_config(site, site_keys)
                blocks.fact(self.output, f"Merged site_config keys into {site}", ", ".join(site_keys))

    def _hook_script(self, value: str, deploy_image: str, extra_env: dict[str, str] | None = None) -> str:
        """``set -e`` + exported env + resolved content, so no exec env passthrough is needed."""
        core = {"SITE_NAME": self.site, "BENCH_PATH": str(self.bench_path), "DEPLOY_IMAGE": deploy_image}
        if self._migrate_status is not None:
            core["MIGRATE_STATUS"] = self._migrate_status
        if self._migrate_log_container is not None:
            core["MIGRATE_LOG_FILE"] = self._migrate_log_container
            core["MIGRATE_LOG_FILE_HOST"] = str(self._migrate_log_host)
        if extra_env:
            core.update(extra_env)
        env = hook_env(core, self.switch_config)
        return hook_script(value, env)

    def _run_host_hook(
        self, value: str | None, phase: str, deploy_image: str, extra_env: dict[str, str] | None = None
    ) -> None:
        if not value:
            return
        self.output.change_head(f"Running {phase} hook (host)")
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as fh:
            fh.write(self._hook_script(value, deploy_image, extra_env))
            script_path = fh.name
        try:
            # Streamed, not captured: a deploy hook's output after a failure is what an operator
            # goes looking for, and capturing it meant stderr was read only on failure and thrown
            # away otherwise, with stdout arriving in one block at the end.
            try:
                self.output.live_lines(
                    cast(
                        "Iterator[tuple[str, bytes]]",
                        run_command_with_exit_code(["bash", script_path], stream=True, cwd=str(self.bench_path)),
                    ),
                    line_filters=DOCKER_LINE_NOISE,
                )
            except DockerException as e:
                raise DeployError(f"{phase} hook (host) failed (exit {e.output.exit_code})") from e
        finally:
            with contextlib.suppress(OSError):
                Path(script_path).unlink()

    def _run_container_hook(
        self, value: str | None, phase: str, deploy_image: str, extra_env: dict[str, str] | None = None
    ) -> None:
        if not value:
            return
        if not self._frappe_running():
            self.output.warning(f"Skipping {phase} hook: no running frappe container.")
            return
        self.output.change_head(f"Running {phase} hook (container)")
        logs_dir = host_bench_dir(self.bench_path) / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        name = f".fm_hook_{phase}_{int(time.time())}.sh"
        host_script = logs_dir / name
        container_script = f"{CONTAINER_BENCH_DIR}/logs/{name}"
        host_script.write_text(self._hook_script(value, deploy_image, extra_env))
        try:
            result = self._exec_frappe(f"bash {container_script}")
            for line in getattr(result, "stdout", None) or []:
                if line.strip():
                    self.output.print(line.strip())
        except Exception as e:
            raise DeployError(f"{phase} hook (container) failed: {e}") from e
        finally:
            with contextlib.suppress(OSError):
                host_script.unlink()

    def _migrate(self, deploy_image: str) -> bool:
        """Run bench migrate in a one-shot container from the newly-pinned image, per SITE.

        Every site the bench serves gets its own migrate, because every site has its own
        schema: one image swap moves the code under all of them at once, so migrating one and
        not the rest leaves those sites running new code against an old schema. They run in
        order, primary first, and the first failure stops the rest: the pipeline keeps the OLD
        image on a migrate failure, and `bench migrate` is resumable, so re-running the switch
        after the fix skips what already succeeded and picks up where it stopped.

        A custom ``[switch].migrate_command`` is run ONCE, exactly as written. It replaces the
        whole command including the site selector, so fanning it out would run the operator's
        own command N times against whatever site they named in it.

        The full migrate output is persisted to ``logs/deploy-migrate-<ts>.log``
        (bind-mounted: readable by host AND container hooks) and exported to hook
        env as MIGRATE_LOG_FILE / MIGRATE_LOG_FILE_HOST -- on failure too, so
        after_migrate notification hooks can ship the log. One log for the step, carrying
        every site's output in order, so the hook contract stays a single file.

        ``[switch].migrate_timeout`` is enforced INSIDE the container, by wrapping
        the command in coreutils ``timeout``: a wedged migrate (lock wait, hung
        patch) has to be killed where it runs, because the drain of a live child
        never returns and abandoning the wait on the host would leave the migrate
        running against the DB under an open maintenance window. ``<= 0`` means no
        budget (the pre-timeout behaviour), and it applies PER SITE.
        """
        budget = self.switch_config.migrate_timeout
        log_name = f"deploy-migrate-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}.log"
        self._migrate_log_host = host_bench_dir(self.bench_path) / "logs" / log_name
        self._migrate_log_container = f"{CONTAINER_BENCH_DIR}/logs/{log_name}"
        collected: list[str] = []

        def _persist() -> None:
            try:
                self._migrate_log_host.write_text("\n".join(ln.rstrip("\n") for ln in collected))
            except OSError as e:
                self.output.warning(f"Could not write migrate log to {self._migrate_log_host}: {e}")

        custom = self.switch_config.migrate_command
        runs = [(None, custom)] if custom else [(site, f"--site {site} migrate") for site in self.sites]

        for site, command in runs:
            where = f" for {site}" if site else ""
            self.output.change_head(f"Running migrations{where} (one-shot new-image container)")
            argv = f"{BENCH_BIN} {command}"
            if budget > 0:
                argv = f"timeout {budget} {argv}"
            if site:
                collected.append(f"===== {site} =====")
            self._mark_site(site or "*", "started", deploy_image)
            try:
                # `--entrypoint {BENCH_BIN or timeout}` used to replace /entrypoint.sh outright,
                # so the gosu/setpriv uid remap (update_uid_gid) never ran and `--user frappe`
                # resolved by NAME to the image's baked uid 1000, not the host's USERID/USERGROUP
                # -- a host whose user isn't uid 1000 got a bare PermissionError on the
                # bind-mounted logs/ the instant this container wrote to it. Routing through the
                # image's own lightweight /exec-entrypoint.sh (same as every other one-shot
                # `compose run` -- bench_app.py, bench_orchestrator.py, bench_docker.py) keeps
                # that remap and drops the name-based user override entirely. exec-entrypoint.sh
                # never cds, and the image's own WORKDIR is /workspace (one level above the
                # bench), so bench needs the same --workdir those call sites pass.
                # No `stream=False`: the compose decorator tees a streamed run, so this still
                # returns a SubprocessOutput for the migrate log AND puts bench's own progress on
                # screen. It is the longest wait in a deploy, and the only one whose child says
                # what it is doing while it does it.
                result = self.docker.compose.run(
                    service=FRAPPE_SERVICE,
                    entrypoint="/exec-entrypoint.sh",
                    command=argv,
                    workdir=CONTAINER_BENCH_DIR,
                    rm=True,
                )
            except DockerException as e:
                out = getattr(e, "output", None)
                collected.extend(getattr(out, "combined", None) or [str(e)])
                _persist()
                if budget > 0 and getattr(out, "exit_code", None) == TIMEOUT_EXIT_CODE:
                    raise DeployError(
                        f"Migration{where} exceeded \\[switch].migrate_timeout ({budget}s) and was killed. "
                        f"The migrate log is at {self._migrate_log_host}; a lock wait or a hung patch "
                        "is the usual cause. Raise \\[switch].migrate_timeout (0 disables the budget) "
                        "and re-run -- bench migrate is resumable.",
                    ) from e
                if getattr(out, "exit_code", None) == INTERRUPTED_EXIT_CODE:
                    # Ctrl-C reached the container before this thread: same outcome either way.
                    self._migrate_interrupted_site = site
                    raise KeyboardInterrupt from e
                raise
            except KeyboardInterrupt:
                # fm's own thread saw the interrupt before (or instead of) the container's.
                self._migrate_interrupted_site = site
                _persist()
                raise
            collected.extend(getattr(result, "combined", None) or [])
            self._mark_site(site or "*", "done", deploy_image)
            if site:
                self.output.effect(f"Migrations applied to {site}")

        _persist()
        if custom:
            self.output.effect("Migrations applied")
        return True

    def _notify_after_migrate(self, new_image: str) -> None:
        """Failure-path after_migrate hooks (notifications): best-effort, container
        then host, with MIGRATE_STATUS=failed and the persisted migrate log in the
        hook env. A broken notification hook must never mask the migrate error."""
        for value, phase, runner in (
            (self._switch_hook("after_migrate"), "after_migrate", self._run_container_hook),
            (self._switch_hook("after_migrate", host=True), "host_after_migrate", self._run_host_hook),
        ):
            try:
                runner(value, phase, new_image)
            except Exception as e:
                self.output.warning(f"{phase} hook failed on the migrate-failure path (continuing): {e}")

    def _run_after_switch_hooks(self, outcome: str, new_image: str, old_image: str | None) -> None:
        """Fire the terminal ``after_switch`` hooks (container then host), once, best-effort.

        Called from ``deploy``'s finally on EVERY exit -- success and every failure -- after fm's
        own recovery (compose restore, maintenance unwind, record), so the bench is in its final
        state when the hook runs. Best-effort like ``_notify_after_migrate``: a broken terminal
        hook must never mask the deploy's own result. Unconfigured hooks are skipped (real no-op).

        ``DEPLOY_OUTCOME`` is succeeded | rolled_back | halted | aborted. Non-success outcomes carry
        ``FAILED_IMAGE`` (the image being deployed); a rollback also carries ``ROLLBACK_REASON``
        (migrate_failed | health_check_failed) and ``ROLLBACK_TO_IMAGE`` (the image now live again).
        ``ROLLBACK_TO_IMAGE``, not ``ROLLBACK_IMAGE``: ``hook_env`` already exports the
        ``[switch].rollback_image`` bool under that name, so the target image needs its own.
        """
        extra = {"DEPLOY_OUTCOME": outcome}
        if outcome != "succeeded":
            extra["FAILED_IMAGE"] = new_image or ""
        if outcome == "rolled_back":
            extra["ROLLBACK_REASON"] = self._rollback_reason or ""
            extra["ROLLBACK_TO_IMAGE"] = old_image or ""
        for value, phase, runner in (
            (self._switch_hook("after_switch"), "after_switch", self._run_container_hook),
            (self._switch_hook("after_switch", host=True), "host_after_switch", self._run_host_hook),
        ):
            if not value:
                continue
            try:
                runner(value, phase, new_image, extra_env=extra)
            except Exception as e:
                self.output.warning(f"{phase} hook failed (continuing): {e}")

    def _current_deployed_image(self) -> str | None:
        deployments = self.config.deployments
        if deployments and deployments.current:
            return deployments.current.app_image
        return None

    def _current_deployed_nginx_image(self) -> str | None:
        deployments = self.config.deployments
        if deployments and deployments.current:
            return deployments.current.nginx_image
        return None

    def _image_digest(self, image: str) -> str | None:
        """``image``'s registry digest as the daemon sees it RIGHT NOW, as a full
        ``repo@sha256:...`` reference, or None for a never-pushed build.

        Read at record time, never guessed: an image built locally and never pushed
        carries no RepoDigests, and recording one anyway would pin bytes the registry
        never attested.

        Matched to THIS repository rather than taking the first entry. One image pushed to two
        registries carries one RepoDigest per registry, and the manifests can digest differently,
        so the first entry may belong to the other one. Stapling that digest onto this
        repository's name produces a reference that resolves nowhere, and a rollback then refuses
        mid-incident while the right bytes sit on the host. `container_image_digest` already
        filters this way.
        """
        repository = ImageRef.parse(image).name
        for entry in self.docker.image_repo_digests(image, with_repository=True):
            name, _, digest = entry.partition("@")
            if name == repository:
                return f"{repository}@{digest}"
        return None

    def _record(
        self,
        new_image: str,
        migrate_status: str,
        nginx_image: str,
        backups: dict[str, Path] | None = None,
        hook_failed: list[str] | None = None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        deployments = self.config.deployments or Deployments()
        # `_record_as` when a rollback pinned the target to a digest: the bytes deployed are the
        # digest's, but what goes in the record is the reference the operator named. Without it a
        # rollback rewrote the bench's recorded image to `repo@sha256:...`, so `fmx info` and
        # `--json` answered with a digest where every reader expects a tag.
        entry = Deployment(
            app_image=self._record_as or new_image,
            app_digest=self._image_digest(new_image),
            nginx_image=nginx_image,
            deployed_at=now,
            migrate_status=migrate_status,
            backups={site: str(path) for site, path in (backups or {}).items()},
            hook_failed=list(hook_failed or []),
        )
        # Re-recording the image that is ALREADY current (the health-gate rollback
        # re-pins the running old image) must not rotate it into previous: previous
        # would collapse onto current, turning the operator's next escape hatch
        # (`fm switch --previous`) into a redeploy of what is already live and
        # stranding the genuinely older release.
        current = deployments.current
        if not current or current.app_image != new_image:
            deployments.previous = current
        deployments.current = entry
        deployments.last_at = now
        # The SAME record for both `current` and the appended history row, not a copy: one
        # object written by exactly one function is the kind that cannot drift.
        deployments.history.append(entry)
        # Every call reaching `_record` is a committed, non-parked outcome by construction: every
        # parked branch raises its own error before (or instead of) calling this, so clearing here
        # is unconditional rather than needing its own flag.
        deployments.in_progress = None
        self.config.deployments = deployments
        self.config.export_to_toml(self._config_path())
        # Both tags are locals here and reached no surface: "Deployed X" never said what X
        # replaced, which is also where `fm switch --previous` would now land.
        if deployments.previous:
            self.output.info(
                f"Replaced {deployments.previous.app_image}; 'fmx switch --previous' now rolls back to it"
            )

    def _in_progress(self) -> InProgressDeploy | None:
        deployments = self.config.deployments
        return deployments.in_progress if deployments else None

    def _schema_moved(self) -> bool:
        ip = self._in_progress()
        return bool(ip and ip.schema_moved)

    def _save_in_progress(self) -> None:
        self.config.export_to_toml(self._config_path())

    def _set_worker_pin_target(self, image: str | None, nginx_image: str | None) -> None:
        """Record `in_progress.worker_image`/`worker_nginx_image` -- what the workers compose
        should be pinned to right now -- BEFORE `pin_workers_to_current_deployment` derives and
        writes it, so a kill between the two leaves the record already naming what the file
        either already shows or will show on the very next re-pin (bring-up or retry). `image`
        may be None (a revert with no prior deployment to fall back to); `worker_pin_set` is what
        tells that apart from "never recorded" (see `InProgressDeploy.pinned_image`). No-op
        outside a park: a deploy with no `in_progress` open pins straight off `deployments.current`
        once this run's own `_record` lands, with nothing in between to race.
        """
        ip = self._in_progress()
        if ip is not None:
            ip.worker_image = image
            ip.worker_nginx_image = nginx_image
            ip.worker_pin_set = True
            self._save_in_progress()

    def _begin_in_progress(
        self, new_image: str, nginx_image: str | None, old_image: str | None, restore_db_requested: bool = False
    ) -> None:
        """Write `[deployments.in_progress]` the moment this switch could leave the bench parked:
        right after the compose re-pin, before maintenance/drain/backup/migrate run. A kill from
        here on is recorded; one before it changed nothing on disk to record.

        Re-entering `deploy()` while a switch is ALREADY parked -- finishing it (same target
        image) or going back (`--previous --restore-db`, target is `from_image`) -- CARRIES the
        existing record forward instead of replacing it: `from_image`, `backup_dir` and `sites`
        describe the state BEFORE this run started, and a fresh failure here must not erase them.
        Losing `from_image` strands the rollback target; losing `backup_dir`/`sites` makes a
        still-parked bench look brand new (nothing migrated, no backup) to the next failure's
        `_schema_moved()`/`_unfinished_switch_message()` read. Only the target-facing fields move:
        `restore_db_requested` (like `restore_db_dir`) names what the ORIGINAL park's life has
        seen, not this run alone, so a carried record keeps whatever it already had rather than
        being reset to this run's own `restore_db_requested` (a finishing/go-back run that itself
        requests no restore must not erase a TRUE recorded by an earlier attempt in the same park).
        """
        deployments = self.config.deployments or Deployments()
        carried = deployments.in_progress
        if carried is not None:
            carried.app_image = new_image
            carried.nginx_image = nginx_image
            carried.started_at = datetime.now(UTC).isoformat()
            carried.phase = "prepare"
            # A fresh attempt re-pins forward immediately after this (the very next step in
            # `_deploy_impl`); resetting here closes the narrow window between the two where a
            # concurrent reader would otherwise see `pinned_image` still naming wherever the
            # PRIOR attempt's abort/rollback left it rather than this run's own target.
            carried.worker_image = None
            carried.worker_nginx_image = None
            carried.worker_pin_set = False
            deployments.in_progress = carried
        else:
            deployments.in_progress = InProgressDeploy(
                app_image=new_image,
                nginx_image=nginx_image,
                from_image=old_image,
                started_at=datetime.now(UTC).isoformat(),
                phase="prepare",
                # Explicit even when False: this is the FIRST record of this park, written by a
                # fmx new enough to know the field, so "no restore requested (yet)" is now a
                # PROVEN fact rather than the unrecorded None an older fmx's park would leave.
                restore_db_requested=restore_db_requested,
            )
        self.config.deployments = deployments
        self._save_in_progress()

    def _set_phase(self, phase: str) -> None:
        ip = self._in_progress()
        if ip is not None:
            ip.phase = phase
            self._save_in_progress()

    def _enter_migrate_phase(self) -> None:
        ip = self._in_progress()
        if ip is not None:
            ip.phase = "migrate"
            ip.all_sites = bool(self.switch_config.migrate_command)
            self._save_in_progress()

    def _mark_site(self, site: str, status: str, image: str) -> None:
        ip = self._in_progress()
        if ip is not None:
            ip.sites[site] = SiteMigration(status=status, image=image)
            self._save_in_progress()

    def _record_backup_dir(self, backup_dir: Path, quiesced: bool) -> None:
        ip = self._in_progress()
        if ip is not None:
            ip.backup_dir = str(backup_dir)
            ip.backup_quiesced = quiesced
            self._save_in_progress()

    def _record_restore_db_dir(self, restore_db_dumps: dict[str, Path]) -> None:
        """Persist the operator's --restore-db source (NOT backup_dir, fm's own insurance of the
        CURRENT database) the moment this run attempts it -- before any park, so a decline/Ctrl-C
        partway through the loop below still leaves a resume able to find the right dump. Every
        site's dump lands in the same directory (`_backup_all` always writes one bench-wide dir,
        and `current.backups`/a carried `backup_dir` both come from that same call), so the first
        dump's parent names it. `restore_db_requested` flips to True in the same write, even on a
        record a prior, already-parked attempt first created as False: a go-back resume that is
        THIS park's first ever --restore-db still proves it from here on.
        """
        ip = self._in_progress()
        if ip is not None and restore_db_dumps:
            ip.restore_db_dir = str(next(iter(restore_db_dumps.values())).parent)
            ip.restore_db_requested = True
            self._save_in_progress()

    def _clear_in_progress(self) -> None:
        deployments = self.config.deployments
        if deployments and deployments.in_progress is not None:
            deployments.in_progress = None
            self.config.deployments = deployments
            self._save_in_progress()

    def unfinished_switch_suggestions(self) -> list[str]:
        """The three ways out of a parked switch (Parking's "Finish it" / "Go back" /
        "Accept it"), for a refusal or the parked error's own `suggestions`."""
        ip = self._in_progress()
        bench = self.config.name
        return [
            f"Finish it:  fmx switch {bench} {ip.app_image}",
            f"Go back:    fmx switch {bench} --previous --restore-db",
            f"Accept it:  fmx switch {bench} --dismiss",
        ]

    def _unfinished_switch_message(self, cause: BaseException | str | None = None) -> tuple[str, list[str]]:
        """(message body, suggestions) for the approved FAILED SWITCH report."""
        ip = self._in_progress()

        def _were(names: list[str]) -> str:
            return f"{', '.join(names)} {'was' if len(names) == 1 else 'were'}"

        if ip.all_sites:
            mark = ip.sites.get("*")
            if mark is not None and mark.status == "done":
                first = f"The switch to {ip.app_image} stopped after the migration finished."
            elif mark is not None and mark.status == "started":
                first = f"The switch to {ip.app_image} stopped during the migration."
            else:
                first = f"The switch to {ip.app_image} stopped before the migration."
        else:
            done = sorted(s for s, m in ip.sites.items() if m.status == "done")
            partial = sorted(s for s, m in ip.sites.items() if m.status == "started")
            untouched = sorted(set(self.sites) - set(done) - set(partial))
            if partial:
                first = f"The switch to {ip.app_image} stopped while migrating {', '.join(partial)}"
                if done:
                    first += f"; {_were(done)} migrated"
            elif done and not untouched:
                first = f"The switch to {ip.app_image} stopped after migrating every site"
            elif done:
                first = f"The switch to {ip.app_image} stopped after migrating {', '.join(done)}"
            else:
                first = f"The switch to {ip.app_image} stopped before any site was migrated"
            if untouched and (partial or done):
                first += f"; {_were(untouched)} not migrated"
            first += "."
        lines = [first]
        if isinstance(cause, KeyboardInterrupt):
            lines.append("  What failed: interrupted (Ctrl-C).")
        elif cause is not None and str(cause):
            lines.append(f"  What failed: {cause}")
        lines.append("  The bench is parked: maintenance page on, workers stopped, jobs wait in redis.")
        if ip.backup_dir:
            lines.append(f"  Backups from before the migration: {ip.backup_dir}/")
        return "\n".join(lines), self.unfinished_switch_suggestions()

    def _switch_failure_details(self, new_image: str, old_image: str | None) -> dict:
        """Structured facts for a failed ``fmx switch --json``: ``DEPLOY_OUTCOME``, whether the
        bench is PARKED, how far it got, and which image the web containers actually run NOW --
        not ``current``, which keeps naming the pre-switch image until a park is finished (see
        ``_begin_in_progress``). A parked failure's own next-step commands already ride the
        envelope through ``_unfinished_switch_error``'s ``suggestions``, so none are repeated here.
        """
        outcome = self._deploy_outcome or "aborted"
        ip = self._in_progress()
        parked = self._schema_moved()
        # Not the same fact as `parked`, in either direction: a park under `[switch].maintenance =
        # never` raises no page at all, and every unparked exit has already run `_unwind_maintenance`
        # inside `_deploy_impl` by the time this is built, so whatever it raised is down again.
        maintenance = parked and (self._maintenance_touched_this_run or (ip is not None and ip.maintenance_recorded))
        details: dict = {"outcome": outcome, "parked": parked, "maintenance": maintenance}
        if ip is not None:
            details["stage"] = ip.phase
        if parked:
            # The swap step (phase swap/health/finalize) already re-pinned the web containers to
            # `new_image`; prepare/migrate never reached it, so the old containers are still live.
            details["image"] = new_image if ip.phase in ("swap", "health", "finalize") else old_image
            if ip.all_sites:
                # B97: a custom [switch].migrate_command runs once for the whole bench, leaving no per-site record.
                details["sites_migrated"] = "unknown: custom migrate_command has no per-site record (B97)"
            else:
                details["sites_migrated"] = {
                    "done": sorted(s for s, m in ip.sites.items() if m.status == "done"),
                    "in_progress": sorted(s for s, m in ip.sites.items() if m.status == "started"),
                }
        else:
            # Not parked: `_record`/`rollback` (or neither, for an early abort) already committed
            # whatever image is really live, so `current` is ground truth here.
            details["image"] = self._current_deployed_image() or old_image
        return details

    def _unfinished_switch_error(self, cause: BaseException | str | None = None) -> DeployError:
        text, suggestions = self._unfinished_switch_message(cause)
        return DeployError(text, suggestions=suggestions)

    def _halted_no_park_message(self, headline: str, old_image: str | None, maintenance: bool) -> tuple[str, list[str]]:
        """(message body, suggestions) for a HALTED report with no park (schema never moved):
        the health-gate and background-tier-swap halts when rollback is unavailable/disabled.

        Only claims "in maintenance mode" when THIS run actually raised it (``maintenance``,
        the same flag that gated `set_maintenance_mode(1)` earlier in the pipeline) -- a
        ``--no-migrate`` run never raised it, so the site is merely unreachable, not 503ing its
        maintenance page -- and names ``fmx jobs resume`` whenever RQ is still suspended, since
        nothing on this path resumes it (resuming into an unhealthy, unrecorded-rollback image
        is worse than a paused queue).
        """
        reason = (
            "rollback is disabled for this bench (\\[switch].rollback_image = false)"
            if old_image
            else "there is no previous image to roll back to"
        )
        mode = " in maintenance mode" if maintenance else ""
        lines = [f"{headline} and is halted{mode}: {reason}."]
        if self.rq_already_suspended():
            lines.append(f"  Background jobs are paused. Resume them once fixed: fmx jobs resume {self.config.name}")
        suggestions = [
            f"Check the new containers: 'fmx logs {self.config.name}'",
            *([f"Roll back by hand: 'fmx switch {self.config.name} {old_image}'"] if old_image else []),
        ]
        return "\n".join(lines), suggestions

    def _report_parked(self) -> None:
        """Print the parked report directly, for the interrupt path: nothing is raised there, so
        the KeyboardInterrupt re-raise above this keeps the process exiting 130."""
        text, suggestions = self._unfinished_switch_message(KeyboardInterrupt())
        self.output.display_error(text)
        for suggestion in suggestions:
            self.output.print(f"  • {suggestion}", emoji_code="")

    def backups_from(self, backup_dir: str) -> dict[str, Path]:
        """Reconstruct {site: dump path} for a backup_dir an earlier `_backup_all` wrote: the
        naming (`db-<db_name>.sql`) is deterministic from each site's OWN db name, so the
        directory alone (what `in_progress.backup_dir` records) is enough to find them again."""
        result: dict[str, Path] = {}
        base = Path(backup_dir)
        for site in self.sites:
            _, db_name = self._db_manager(site)
            if not db_name:
                continue
            candidate = base / f"db-{db_name}.sql"
            if candidate.exists():
                result[site] = candidate
        return result

    def dismiss_unfinished_switch(self) -> None:
        """`fmx switch --dismiss`: accept a parked switch as final rather than finishing or
        reverting it. A no-op when the bench is not parked; callers check first to report that.

        Refuses when frappe is not running: `_unwind_maintenance` silently skips the
        `maintenance_mode` clear in that case (there is nothing to clear it ON) and
        `resume_workers` only warns, so dismissing anyway would print "maintenance off, jobs
        resumed" and clear the record while the site still serves 503 with no parked warning
        left anywhere to explain why. Starting the bench first gives both steps something to act
        on.
        """
        self._require_image_mode()
        ip = self._in_progress()
        if ip is None:
            return
        if not self._frappe_running():
            raise DeployError(
                f"{self.config.name} is stopped; start it first ('fmx start {self.config.name}'), "
                f"then run 'fmx switch {self.config.name} --dismiss'."
            )
        image = ip.app_image
        self._unwind_maintenance()
        self._clear_in_progress()
        self.output.effect(f"Dismissed the unfinished switch to {image}; maintenance off, jobs resumed")

    def _check_sites_before_deploy(self) -> None:
        """Reconcile `[sites]` against the disk, before anything is fetched or stopped.

        Checked first, and refused outright: a half-made site (`[site_creation]`). A kill or a
        caught failure during `fmx create` can leave `new-site` run but the bench's own record of
        it unfinished; switching such a bench runs every per-site step -- dump, migrate, restore --
        against a site fmx itself does not yet consider done, the same `fmx delete BENCH/SITE` gap
        `create_command_sitename_callback` refuses a second `fmx create` for.

        The remaining two directions are not symmetric, which is why one warns and the other
        refuses.

        On disk but unrecorded: warned and left alone, the same rule `fm delete` follows, because
        migrating a schema fm disclaimed ownership of turns any breakage into damage fm caused.
        The deploy is still valid for the sites fm does own, so it continues; the warning is louder
        than at delete, since an unmigrated site keeps serving, now against new code.

        Recorded but absent: refused, because every per-site step below -- dump, migrate, restore --
        addresses a site by name and cannot skip one. The deploy WILL fail; the only question is
        how much downtime is spent first, and reaching the backup step means maintenance mode is
        already up and the workers are already drained. This is what an interrupted
        `fm delete BENCH/SITE` leaves behind, and re-running that command finishes the removal
        (`Bench.remove_site` treats an absent site as the record being all that is left), so the
        refusal names a repair that works rather than one that happens to fit some cases.

        An empty `on_disk` means "cannot tell" (unreadable directory), never "nothing exists", so
        it refuses nothing -- the same rule `resolve_primary_site` follows.
        """
        # getattr: a config double in tests, or a bench saved before this field existed, may not
        # carry it -- same tolerance `bench_service.py`/`bench_info.py` use for the same field.
        site_creation = getattr(self.config, "site_creation", None)
        if site_creation is not None:
            unfinished = site_creation.site
            raise DeployError(
                f"Creating {unfinished} on {self.bench.name} was interrupted, so the site is half "
                f"made\n"
                f"  Remove it:  fmx delete {self.bench.name}/{unfinished}"
            )

        for site in self.bench.unmanaged_site_dirs():
            self.output.warning(
                f"sites/{site}/ exists on disk but is not in bench_config.toml. This deploy will "
                f"NOT migrate it, so it will run the new image against its old schema. Migrate it "
                f"yourself with: fmx shell {self.bench.name} -c 'bench --site {site} migrate'",
            )

        on_disk = read_sites_on_disk(self.bench_path)
        if not on_disk:
            return
        absent = [site for site in self.sites if site not in on_disk]
        if not absent:
            return
        repairs = " ".join(f"fmx delete {self.bench.name}/{site}" for site in absent)
        raise DeployError(
            f"{self.bench.name} records {', '.join(absent)} in bench_config.toml, but "
            f"sites/<name>/site_config.json does not exist. Every deploy step runs per site, so "
            f"this would fail partway through -- after maintenance mode is up and the workers are "
            f"drained. That is what an interrupted removal leaves behind; finish it with: {repairs}",
        )


    def _raise_maintenance_window(self, *, confirm_required: bool = True) -> None:
        """Turn Frappe's `maintenance_mode` on for THIS run and record that it did.

        Shared by both placements the `drain`/`migrate` maintenance values use in
        `_deploy_impl` -- before the drain gate for `drain`, after it for `migrate` -- so the
        two call sites cannot drift on what "raising the page" actually does.

        `confirm_required=False` only when `_deploy_impl` is resolving a park whose own earlier
        health gate already found THESE live containers unresponsive: see
        `set_maintenance_mode`'s matching parameter for why a park recovery must not re-fail the
        same dead confirm the original park already recorded.
        """
        self.output.change_head("Enabling maintenance mode")
        self._maintenance_touched_this_run = True
        self.set_maintenance_mode(1, enable_confirm_required=confirm_required)
        self.output.print("Enabled maintenance mode")

    def _report_maintenance_window(self, switch_maintenance: str, overridden: bool) -> None:
        """Print the one line "The maintenance window gets one name and three settings" promises
        before the pipeline's own steps start: silent for the default (`drain`, no `--maintenance`
        flag this run), otherwise names the effective value and where it came from. `never` also
        names what fmx cannot verify, since picking it is the operator's own assertion that the
        migration is additive.
        """
        if switch_maintenance == "drain" and not overridden:
            return
        source = "this run only" if overridden else "from \\[switch].maintenance"
        suffix = "; fmx cannot check that this migration only adds things" if switch_maintenance == "never" else ""
        blocks.fact(self.output, "Maintenance window", f"{switch_maintenance} ({source}){suffix}")

    def deploy(
        self,
        new_image: str,
        nginx_image: str | None = None,
        rolling: bool | None = None,
        migrate_override: bool | None = None,
        maintenance_override: Literal["drain", "migrate", "never"] | None = None,
        restore_db_dumps: dict[str, Path] | None = None,
        prune_keep: int | None = None,
        restore_confirmed: bool = False,
        drain: bool = True,
        pull: bool = False,
        record_as: str | None = None,
    ) -> None:
        """Run the image deploy to ``new_image``, firing the terminal ``after_switch`` hook.

        Uses the rolling web swap when eligible (see ``rolling_eligible``) and the old stack is up;
        otherwise the recreate-swap. ``rolling`` is the ``--rolling/--no-rolling`` override.
        ``migrate_override`` overrides ``[switch].migrate`` for THIS run only (rollbacks pass False:
        old code must never migrate a newer schema). ``restore_db_dumps`` maps SITE to a dump
        imported before the swap -- code and data go back together, for every site the rollback
        covers -- at the quiesced point ONLY when this run's maintenance page actually went up
        (``[switch].maintenance`` wasn't ``never``); otherwise the site keeps serving while the
        import runs, and the import can race a live write. A restore is a schema-grade step: it
        gates maintenance/rolling exactly like a migrate, and each one is confirmed before it
        runs unless ``restore_confirmed``
        (``--yes``). ``drain`` is the ``--drain/--no-drain`` override of ``[workers].drain`` for
        THIS run only (see ``_deploy_impl``'s drain-gate comment for what ``--no-drain`` does).
        ``maintenance_override`` overrides ``[switch].maintenance`` for THIS run only
        (``--maintenance drain|migrate|never``); ``None`` leaves the bench's own config in effect.

        Thin wrapper over ``_deploy_impl``: it captures the pre-deploy image and, whatever happens,
        fires ``after_switch`` exactly once with the classified ``DEPLOY_OUTCOME`` -- succeeded |
        rolled_back | halted | aborted. ``_deploy_impl`` sets the outcome at each terminal decision;
        anything it raises without classifying is ``aborted`` (failed before any change). On any
        failure the propagating exception also gets a ``.details`` dict (see
        ``_switch_failure_details``), which ``main.py``'s generic handler renders into a failed
        ``--json`` run's envelope -- the one place a program can read outcome/parked/image/stage.

        ``nginx_image`` is the operator's explicit ``--nginx-image``, if any -- the first source
        ``_resolve_nginx_image`` considers. Omitted, the companion is resolved from ``new_image``'s
        own ``fm.nginx.image`` label.
        """
        old_image = self._current_deployed_image()
        self._deploy_outcome = None
        self._rollback_reason = None
        try:
            self._deploy_impl(
                new_image,
                old_image,
                nginx_image=nginx_image,
                rolling=rolling,
                migrate_override=migrate_override,
                maintenance_override=maintenance_override,
                restore_db_dumps=restore_db_dumps,
                prune_keep=prune_keep,
                restore_confirmed=restore_confirmed,
                drain=drain,
                pull=pull,
                record_as=record_as,
            )
            if self._deploy_outcome is None:
                self._deploy_outcome = "succeeded"
        # BaseException: a Ctrl-C (KeyboardInterrupt) is not caught by `except Exception` and
        # must still classify as aborted and propagate, not be swallowed into a reported success.
        except BaseException as exc:
            if self._deploy_outcome is None:
                self._deploy_outcome = "aborted"
            # Attribute assignment, not a constructor kwarg: the exception already exists by the
            # time outcome/park are classified, and `main.py`'s handler reads `.details` off
            # whatever it catches regardless of type -- a bare KeyboardInterrupt gets one too,
            # harmlessly (exit 130 never renders it).
            with contextlib.suppress(Exception):
                exc.details = {
                    **(getattr(exc, "details", None) or {}),
                    **self._switch_failure_details(new_image, old_image),
                }
            raise
        finally:
            # Any exit where no schema moved has nothing left for a person to decide about:
            # clear the park HERE, once, rather than at every unwind branch inside
            # `_deploy_impl` -- a future failure point (a non-migrating finalize failure, a
            # `rollback()` that raises before its own `_record`) cannot forget to. A carried
            # park whose `sites` DID move stays: this must never clear a record
            # `_begin_in_progress` carried forward from an earlier, still-parked run.
            if not self._schema_moved():
                self._clear_in_progress()
            self._run_after_switch_hooks(self._deploy_outcome or "aborted", new_image, old_image)

    def _deploy_impl(
        self,
        new_image: str,
        old_image: str | None,
        nginx_image: str | None = None,
        rolling: bool | None = None,
        migrate_override: bool | None = None,
        maintenance_override: Literal["drain", "migrate", "never"] | None = None,
        restore_db_dumps: dict[str, Path] | None = None,
        prune_keep: int | None = None,
        restore_confirmed: bool = False,
        drain: bool = True,
        pull: bool = False,
        record_as: str | None = None,
    ) -> None:
        """Run the switch pipeline; ``deploy`` wraps this to fire the terminal after_switch hook.

        Sets ``self._deploy_outcome``/``self._rollback_reason`` at each terminal decision
        (rolled_back, halted); a clean return is ``succeeded`` and any unclassified raise is
        ``aborted``. ``old_image`` is the pre-deploy image, captured by ``deploy`` before ``_record``.
        """
        self._maintenance_touched_this_run = False
        self._record_as = record_as
        self._require_image_mode()
        self._check_sites_before_deploy()

        # 0. Redis identity preflight: cheapest point to refuse in the whole pipeline, because
        # nothing below has mutated anything yet. See `_refuse_redis_identity_collision`.
        self._refuse_redis_identity_collision()
        if (self.switch_config.migrate if migrate_override is None else migrate_override) and not self._frappe_running():
            # The migrate one-shot starts nothing else, and `fmx stop` took down the bench's own redis it needs.
            raise DeployError(
                f"{self.config.name} is stopped, and this switch migrates. Start it first "
                f"('fmx start {self.config.name}'), then re-run the switch."
            )

        # Resolve both companions ONCE, then carry them: `new_nginx_image` threads through fetch,
        # compose render, worker pin and `_record`; `old_nginx_image` threads to the rolling-swap
        # abort path and the health-gate rollback, both of which re-pin OLD_IMAGE and need ITS
        # companion, never `new_nginx_image`. `old_image` is already present, so resolving its
        # label costs no pull.
        new_nginx_image = self._resolve_nginx_image(new_image, nginx_image)
        old_nginx_image = (
            self._resolve_nginx_image(old_image, self._current_deployed_nginx_image()) if old_image else None
        )

        # Fetch: registry login+pull, or verify a save_load-loaded image is present.
        self.output.change_head(f"Fetching image {new_image}")
        self._fetch_image(new_image, new_nginx_image, force=pull)
        self.output.print(f"Verified {new_image} and {new_nginx_image} present on the daemon")

        # Pre-flight boot check; a failing boot aborts before anything below mutates state.
        self.output.change_head("Pre-flight boot check")
        try:
            self.docker.run(
                image=new_image,
                entrypoint=BENCH_BIN,
                command="version",
                workdir=CONTAINER_BENCH_DIR,
                user="frappe",
                rm=True,
                pull="never",
                stream=False,
            )
        except DockerException as e:
            raise DeployError(f"Pre-flight boot check failed for {new_image}; aborting deploy: {e}") from e

        backup_dir = self.bench_path / "backups" / f"deploy-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}"
        db_dumps: dict[str, Path] = {}
        restore_db_dumps = restore_db_dumps or {}

        snaps = self._snapshot_compose()

        # Captured before `_begin_in_progress` carries the record forward (which overwrites
        # `app_image` to `new_image` either way): a FINISH run is the SAME target image as the
        # park already in progress, which is the one case where the dumps already on disk under
        # its `backup_dir` are the pre-migrate state this run must keep using, not redump.
        pre_ip = self._in_progress()
        carried_backup_dir = pre_ip.backup_dir if pre_ip is not None and pre_ip.app_image == new_image else None
        # Any already-parked bench -- finish OR go-back (`--previous --restore-db`, target is
        # `from_image`) -- has `pre_ip.backup_dir` naming the ORIGINAL pre-migrate dumps. A
        # go-back run still takes its own fresh dump below (useful as ITS OWN rollback
        # insurance), but that dump is of the HALF-MIGRATED schema and must never replace the
        # recorded dir: a second failure's `--previous --restore-db` reads `in_progress.backup_dir`
        # again, and only the original dumps still match the sites not yet migrated back.
        already_parked_backup_dir = pre_ip.backup_dir if pre_ip is not None else None
        # `pre_ip.phase` is read here, before `_begin_in_progress` resets it to "prepare" below:
        # "health" means the live containers right now are the ones THIS SAME park's own health
        # gate already found unresponsive (`_set_phase("health")` runs immediately before the
        # `_health_check()` call that parks on failure) -- "swap"/"finalize" both mean the live
        # containers passed that gate, so only "health" identifies a known-dead target for the
        # maintenance confirm below. Finish or go-back, the live container is the same one either
        # way; only what phase the ORIGINAL failure stopped at says whether it ever answered.
        resolving_dead_health_gate_park = pre_ip is not None and pre_ip.phase == "health"
        # Recorded BEFORE the compose re-render/worker pin below touch disk, and the render
        # moves inside the try right after this: a kill or a disk-full during the render itself
        # must land on one of two known states, never a silently re-pinned compose with nothing
        # recorded. Either the render never ran (old compose, no park -- `deploy()`'s wrapper
        # clears this park since no schema moved) or it is mid-way and the try's handler below
        # restores the snapshots, again leaving no schema-moved park behind.
        self._begin_in_progress(new_image, new_nginx_image, old_image, bool(restore_db_dumps))

        requested = self.switch_config.migrate if migrate_override is None else migrate_override
        migrate = bool(requested)
        # A DB restore changes schema/data under running code the same way a
        # migrate does: same maintenance window, same rolling-eligibility rules.
        schema_step = migrate or bool(restore_db_dumps)
        # The per-run --maintenance flag overrides [switch].maintenance for THIS run only, the
        # same pattern as --migrate/--no-migrate and --drain/--no-drain.
        switch_maintenance = self.switch_config.maintenance if maintenance_override is None else maintenance_override
        # "never" is the operator asserting the migration is additive, i.e. "no page" -- the same
        # assertion that makes this deploy rolling-eligible below. Honour it here or the 503 goes
        # up anyway. The page matters only when there IS a schema step (migrate or --restore-db).
        maintenance = schema_step and switch_maintenance != "never"
        # Whether `db_dumps` below can be trusted as ONE instant, for the restore warning
        # further down: true when nothing could be writing through the dump -- the page is
        # actually about to go up (`maintenance`), or frappe is not serving at all. False only
        # when `[switch].maintenance = never` keeps the site live with no 503 while there IS a
        # schema step -- the operator's own assertion that the migration is additive, which also
        # means nothing holds writes back while the dump and the migrate both run.
        dumps_quiesced = maintenance or not self._frappe_running()
        if schema_step:
            self._report_maintenance_window(switch_maintenance, overridden=maintenance_override is not None)
        # Finishing a park with --no-migrate (or maintenance turned off) makes `maintenance`
        # False for THIS run, but the ORIGINAL park may have put the page up; clearing must
        # still happen at the end, or the park's 503 is orphaned with no record left to explain
        # it (`pre_ip` carries the SAME object `_begin_in_progress` mutates, so a fresh switch's
        # own `set_maintenance_mode(1)` -- which sets this too -- is already covered by `maintenance`).
        park_maintenance = pre_ip is not None and pre_ip.maintenance_recorded

        do_rolling = rolling_eligible(switch_maintenance, rolling) and self._frappe_running()
        if do_rolling and self._rolling_render_stuck():
            # An earlier rolling swap was killed mid-flight and left frappe/nginx scaled with no
            # `container_name` -- `_rolling_swap` cannot resume cleanly onto that (see
            # `_rolling_render_stuck`), but the recreate-swap's own canonical render reduces it
            # back to one container per service as a side effect, so this run heals the bench
            # instead of re-entering the same dead end.
            do_rolling = False
            self.output.warning(
                "An earlier rolling switch was interrupted; finishing this one with a normal swap "
                "instead (brief downtime)",
            )
        if (rolling or do_rolling) and not self._frappe_running():
            self.output.warning(
                "Rolling swap requested but no running web to swap alongside; using recreate-swap.",
            )

        migrate_status = "skipped"
        try:
            # Render image-mode compose pinned to the new image. From here until the swap,
            # every abort path restores the snapshots (old stack keeps serving) -- including a
            # failure in the render/pin itself, now that both run inside this try.
            self.output.change_head("Rendering image-mode compose")
            self.docker_ops.render_image_compose(new_image, new_nginx_image)
            pinned = self._pin_workers(new_image, new_nginx_image)
            if pinned:
                self.output.print(f"Pinned workers ({', '.join(pinned)}) to {new_image}")

            # 'drain' raises the page now, before the drain gate below; 'migrate' raises it AFTER
            # that gate instead, while the site still serves the drain -- see "The maintenance
            # window gets one name and three settings" (xdoc, What we will do). 'never' never
            # reaches here: `maintenance` is already False for it.
            if maintenance and self._frappe_running() and switch_maintenance != "migrate":
                self._raise_maintenance_window(confirm_required=not resolving_dead_health_gate_park)

            # Drain workers (old container); a gate like `fm restart`: proceeding past a
            # timed-out drain would take the backup while a still-busy worker keeps writing, so
            # the dump would not match step 7's quiesced state. Nothing irreversible has happened
            # yet, so abort. The resume is NOT done here -- the pre-swap abort handler resumes on
            # every abort path, so doing it here too would cost a second container exec.
            #
            # --no-drain suspends immediately instead of waiting (the same suspend `fmx jobs pause
            # --no-drain` uses) and interrupts whatever is running. A migrating switch interrupts
            # NOW, before `_migrate` runs below, so nothing keeps writing against a schema that is
            # about to change; a non-migrating switch leaves the interrupt to the swap, which
            # already replaces the worker containers.
            if not drain and self.workers_config.drain and self._frappe_running():
                self.output.warning(
                    "Switching WITHOUT draining: running jobs are interrupted "
                    + (
                        f"before migration starts (SIGINT, force-stop after {self.workers_config.kill_timeout}s)"
                        if migrate
                        else "when the containers are replaced in the swap"
                    )
                )
                self.suspend_workers_now()
                if migrate:
                    self.bench.restart_workers_containers_services(recreate=False, force=False)
            elif not self.drain_workers(
                escape="re-run with --no-drain, or set \\[workers].drain = false, to proceed and "
                "interrupt whatever the workers are doing."
            ):
                busy = f"Drain timed out after {self.workers_config.drain_timeout}s: workers still busy."
                # A carried park stays parked: the handler below resumes nothing, so say only what failed.
                raise DeployError(
                    busy
                    if self._schema_moved()
                    else f"{busy} Deploy aborted before backup/migrate/swap; workers resumed, the old stack keeps "
                    "serving. Raise \\[workers].drain_timeout, re-run with --no-drain to interrupt them, or set "
                    "\\[workers].drain = false to deploy without waiting (in-flight jobs die when interrupted)."
                )

            if maintenance and self._frappe_running() and switch_maintenance == "migrate":
                self._raise_maintenance_window(confirm_required=not resolving_dead_health_gate_park)

            # Backup at the quiesced point WHEN maintenance is up (requests already 503'd and
            # drained workers finished writing, so the dump is the exact pre-migrate state) -- or
            # trivially, when frappe is not running at all. `[switch].maintenance = never` keeps
            # the site live with no page, so a rollback_db restore from THIS run's dump can land
            # behind writes made after it was taken; `dumps_quiesced` is what the restore below
            # warns from.
            requested_backup = self.switch_config.backup_db
            do_backup = schema_step if requested_backup == "auto" else bool(requested_backup)
            if do_backup:
                if carried_backup_dir:
                    # Finishing a parked switch: the dumps under the ORIGINAL backup_dir are the
                    # pre-migrate state, taken before anything in `sites` moved. A fresh dump now
                    # would capture whatever this run's already-migrated sites look like instead,
                    # throwing away the one copy that still matches the sites not yet migrated.
                    db_dumps = self.backups_from(carried_backup_dir)
                    if pre_ip is not None:
                        # The ORIGINAL attempt's own guarantee, not this run's: a resume may
                        # override [switch].maintenance differently, but the dumps on disk
                        # already exist, taken under whatever that attempt actually did.
                        dumps_quiesced = pre_ip.backup_quiesced
                    self.output.info(
                        f"Reusing the {len(db_dumps)} DB dump(s) already taken for this switch: {carried_backup_dir}"
                    )
                else:
                    self.output.change_head("Backing up DB + site config")
                    db_dumps = self._backup_all(backup_dir)
                    if db_dumps:
                        # Wanted the moment a manual restore is considered, and recorded only in
                        # the toml until now.
                        self.output.info(f"Dumped {len(db_dumps)} site(s) to {backup_dir}")
                        if already_parked_backup_dir:
                            # Go-back run: this fresh dump is insurance for THIS run's own
                            # rollback only -- `in_progress.backup_dir` keeps naming the original,
                            # pre-migrate dumps the parked report and a retried go-back still need.
                            self.output.info(f"in_progress.backup_dir stays {already_parked_backup_dir}")
                        else:
                            self._record_backup_dir(backup_dir, dumps_quiesced)
                incomplete = [s for s in self.sites if s not in db_dumps]
                if incomplete and migrate:
                    # A dump was asked for (explicitly, or via auto + a real schema change) and
                    # bench migrate is about to run for every site. Abort while still free:
                    # nothing has been migrated or swapped, and the handler below drops the
                    # page and resumes the workers. Applies the same whether this run just took
                    # a fresh dump or is reusing a carried `backup_dir` from an earlier parked
                    # attempt: a finish run that migrates with no insurance is refused either way.
                    raise DeployError(
                        f"No database backup for {', '.join(incomplete)}, and this switch migrates. "
                        "Nothing was migrated or swapped; the old image keeps serving. Fix the dump "
                        "(see the warning above), or set \\[switch].backup_db = false to migrate "
                        "without one.",
                    )
            elif requested_backup == "auto":
                self.output.effect("Backup skipped (backup_db=auto: no schema change)", changed=False)

            # Restore recorded dumps (rollback path), after the insurance backup of the CURRENT
            # state but before migrate/swap. ``requested``: these are the operator's --restore-db,
            # not fm's own insurance, so each must be confirmed and refuses when it cannot ask.
            # Marked started/done exactly like a migrate: this replaces the site's live data the
            # same way a migrate replaces its schema, so a declined confirmation, a failed import,
            # or a Ctrl-C partway through the set must park rather than silently unwind a bench
            # whose database already changed under a still-live old code path. Recorded BEFORE the
            # loop starts touching sites: a decline/Ctrl-C on the very first site already parks
            # (`_mark_site` below sets `schema_moved`), and a resume must still find the operator's
            # OWN dump rather than reading `backup_dir`'s insurance copy of the current database.
            if restore_db_dumps:
                self._record_restore_db_dir(restore_db_dumps)
            for site, dump in restore_db_dumps.items():
                self._mark_site(site, "started", new_image)
                self._restore_db(site, dump, requested=True, confirmed=restore_confirmed)
                self._mark_site(site, "done", new_image)

            if migrate:
                self._refresh_apps_txt(new_image)
                self._enter_migrate_phase()
                self._run_host_hook(self._switch_hook("before_migrate", host=True), "host_before_migrate", new_image)
                self._run_container_hook(self._switch_hook("before_migrate"), "before_migrate", new_image)
                try:
                    self._migrate(new_image)
                    migrate_status = self._migrate_status = "migrated"
                except KeyboardInterrupt:
                    # A bare KeyboardInterrupt re-raised here is what exits 130.
                    migrate_status = self._migrate_status = "failed"
                    if not self._schema_moved():
                        site = self._migrate_interrupted_site
                        where = f" {site}" if site else ""
                        self.output.display_error(
                            f"Interrupted while migrating{where}; kept old image ({old_image or 'dev/mount'}). "
                            "The migration may be partly applied. Re-running the switch continues it."
                        )
                    # Schema moved: the outer handler below reports Parking instead, and must not
                    # also unwind the page/workers a park needs left alone.
                    raise
                except (DockerException, DeployError) as e:
                    # Migrate failure: no swap, keep old image + report -- migrate is
                    # transactional/resumable so default is keep-old (re-runnable). DeployError is
                    # in the except tuple because ``_migrate`` translates a migrate_timeout kill
                    # into one, and that must land HERE (notify + rollback_db), not the generic
                    # pre-swap abort above.
                    migrate_status = self._migrate_status = "failed"
                    self._notify_after_migrate(new_image)
                    if self.switch_config.rollback_db and db_dumps:
                        if not dumps_quiesced:
                            # `_restore_db`'s own "fm took this minutes ago at the quiesced
                            # point" is only true when the page actually ran -- this run's
                            # [switch].maintenance = never kept the site writing through the
                            # dump, so the restore below can land behind writes made since.
                            self.output.warning(
                                "Restoring dumps taken under \\[switch].maintenance = never: the site kept "
                                "serving writes while they were captured, so this restore may not undo "
                                "everything written since the dump.",
                            )
                        # Every site, in reverse: migrate walked them primary-first and stopped at
                        # the first failure, so unwinding backwards undoes the most recently
                        # changed schema first. Sites migrate never reached are restored too,
                        # harmlessly -- their dump is byte-identical to the schema still on disk.
                        restored: list[str] = []
                        for site in reversed(list(db_dumps)):
                            # A declined external-restore confirmation must not swallow the
                            # migrate failure below: that message is the one worth reading.
                            # Nor must one site's decline stop the remaining restores.
                            try:
                                self._restore_db(site, db_dumps[site])
                                restored.append(site)
                            except RestoreNotConfirmed as declined:
                                self.output.warning(str(declined))
                        if set(restored) == set(db_dumps):
                            # Every touched site is back on the old schema: this is a clean
                            # rollback, not a park -- clearing here is what makes the outer
                            # handler's `_schema_moved()` check see it that way.
                            self._clear_in_progress()
                    # Terminal outcome: old code kept over a schema the migrate may have partly
                    # changed. after_switch(rolled_back) fires from the wrapper so an external-DB
                    # operator can restore their own snapshot. A park (schema still moved) is
                    # reclassified by the outer handler below, which also replaces this message.
                    if not self._schema_moved():
                        self._deploy_outcome = "rolled_back"
                        self._rollback_reason = "migrate_failed"
                    else:
                        self._deploy_outcome = "halted"
                    # The log of the migrate that just failed is already on disk and its path is
                    # in hand; without it the operator is told to "fix" something whose output
                    # they have no way to find.
                    where = f" The migrate log is at {self._migrate_log_host}." if self._migrate_log_host else ""
                    raise DeployError(
                        f"Migration failed; kept old image ({old_image or 'dev/mount'}). "
                        f"Compose reverted, no swap performed. Re-run deploy after fixing: {e}.{where}",
                    ) from e
                self._run_container_hook(self._switch_hook("after_migrate"), "after_migrate", new_image)
                self._run_host_hook(self._switch_hook("after_migrate", host=True), "host_after_migrate", new_image)

            # Switch hooks (pre-restart): host first, then the still-running old container.
            self._run_host_hook(self._switch_hook("before_restart", host=True), "host_before_restart", new_image)
            self._run_container_hook(self._switch_hook("before_restart"), "before_restart", new_image)
        except BaseException as exc:
            # Abort BEFORE the swap (hook/migrate/maintenance/drain failure, OR a Ctrl-C): the OLD
            # stack is still live, so the compose re-pin is ALWAYS reverted here, parked or not.
            # BaseException, not Exception: KeyboardInterrupt derives from BaseException, so a
            # Ctrl-C after the compose has been re-pinned must unwind exactly like any other
            # failure here, not skip straight past this handler to deploy()'s bare `finally`.
            # The web tier is back on OLD; the workers compose was already reverted to the SAME
            # bytes by `_restore_compose` above (both are snapshotted together), but the record
            # still names NEW from the forward pin a few steps back -- record the revert too, or
            # a bring-up re-pin while parked (schema moved, below) would read `in_progress` and
            # push the workers BACK onto NEW.
            self._restore_compose(snaps)
            self._pin_workers(old_image, old_nginx_image)
            if self._schema_moved():
                # Parking: leave the page up and the workers suspended -- report that instead of
                # today's message, except a KeyboardInterrupt, which must keep propagating as-is
                # for exit 130.
                self._deploy_outcome = "halted"
                if isinstance(exc, KeyboardInterrupt):
                    self._report_parked()
                    raise
                raise self._unfinished_switch_error(exc) from exc
            # in_progress is cleared once, generically, by `deploy()`'s wrapper (schema never
            # moved here, by construction): only the maintenance/worker unwind is this branch's.
            self._unwind_maintenance()
            raise

        # Swap: rolling when eligible to minimise dropped requests (not eliminate them -- about
        # one per swap under continuous load), otherwise recreate-swap (the
        # maintenance window covers the brief blip). A failure IN the swap is its own abort
        # window -- the swap paths restore the compose themselves (`_abort_rolling` for rolling;
        # the recreate is already pinned to the image it brought up), but the page and suspended
        # workers are this pipeline's to unwind, or the surviving stack serves 503 while the CLI
        # reports the old image was kept.
        self._set_phase("swap")
        try:
            if do_rolling:
                self.output.change_head("Rolling web swap")
                self._rolling_swap(new_image, new_nginx_image, old_image, old_nginx_image, snaps)
            else:
                # Recreate-swap. No ``--wait``: nginx emerg-exits on the frappe:80 upstream DNS if
                # it wins the startup race, so gate on the frappe curl health check and (re)start
                # nginx once frappe resolves.
                self.output.change_head("Swapping to new image (recreate)")
                self.docker.compose.up(services=[], detach=True, pull="never", stream=False)
                self._up_workers()
        except BackgroundTierSwapError as exc:
            # The web tier already committed to new_image by the time this can ever raise --
            # `_rolling_swap`'s own web-tier abort/finish-forward ran (or did not need to) before
            # this step. Dropping only the maintenance page here (the generic handler below) would
            # leave socketio/schedule simply absent, so route through the SAME two outcomes a
            # failed health check uses further down: park if a migrate is mid-flight, else roll
            # back to old_image (or halt, if rollback is unavailable/disabled) so the bench never
            # lacks these services.
            if self._schema_moved():
                self._deploy_outcome = "halted"
                raise self._unfinished_switch_error(exc) from exc
            if self.switch_config.rollback_image and old_image:
                self.output.warning(f"{exc}; rolling back to previous image.")
                self._deploy_outcome = "halted"
                self.rollback(
                    old_image,
                    old_nginx_image,
                    restore_db_dumps=db_dumps if self.switch_config.rollback_db else None,
                    quiesced=dumps_quiesced,
                )
                self._deploy_outcome = "rolled_back"
                self._rollback_reason = "background_tier_failed"
                raise DeployError(f"{exc}; rolled back to {old_image}.") from exc
            self._deploy_outcome = "halted"
            self._record(new_image, "halted", nginx_image=new_nginx_image)
            text, suggestions = self._halted_no_park_message(str(exc), old_image, maintenance)
            raise DeployError(text, suggestions=suggestions) from exc
        except BaseException as exc:
            # Same BaseException reasoning as the pre-swap handler above: a Ctrl-C mid-swap must
            # still drop the page and resume workers -- unless a schema moved, which parks instead.
            if self._schema_moved():
                self._deploy_outcome = "halted"
                if isinstance(exc, KeyboardInterrupt):
                    self._report_parked()
                    raise
                raise self._unfinished_switch_error(exc) from exc
            # in_progress is cleared once, generically, by `deploy()`'s wrapper (schema never
            # moved here, by construction): only the maintenance/worker unwind is this branch's.
            self._unwind_maintenance()
            raise

        # Health gate (503 = maintenance page = server up; finalize clears it).
        self._set_phase("health")
        self.output.change_head("Health-gating new containers")
        if not self._health_check():
            # Captured now: `rollback()` below runs its OWN health check and would overwrite
            # `_last_health_answer` with ITS result, which is not what failed here.
            last_answer = self._health_check_answer_text()
            if self._schema_moved():
                # A migrating deploy never gets its image rolled back here UNLESS restoring every
                # touched site's dump brings the schema back in step with the old code -- otherwise
                # the new web tier stays up (it at least matches the schema) and the bench parks.
                all_restored = False
                if self.switch_config.rollback_db and db_dumps:
                    if not dumps_quiesced:
                        self.output.warning(
                            "Restoring dumps taken under \\[switch].maintenance = never: the site kept "
                            "serving writes while they were captured, so this restore may not undo "
                            "everything written since the dump.",
                        )
                    restored: list[str] = []
                    for site in list(db_dumps):
                        try:
                            self._restore_db(site, db_dumps[site])
                            restored.append(site)
                        except RestoreNotConfirmed as declined:
                            self.output.warning(str(declined))
                    all_restored = set(restored) == set(db_dumps)
                if all_restored and old_image:
                    self.output.warning(
                        "New image unhealthy; every migrated site's DB was restored -- rolling back to previous image."
                    )
                    self._deploy_outcome = "halted"
                    self.rollback(old_image, old_nginx_image, restore_db_dumps=None)
                    self._deploy_outcome = "rolled_back"
                    self._rollback_reason = "health_check_failed"
                    raise DeployError(
                        f"Deploy of {new_image} failed health check (last answer: {last_answer}); "
                        f"rolled back to {old_image}.",
                    )
                self._deploy_outcome = "halted"
                raise self._unfinished_switch_error(
                    f"the new containers on {new_image} failed health check (last answer: {last_answer})",
                )
            # Unchanged: a deploy that never migrated has nothing to park, so it keeps today's
            # rollback/halt behaviour exactly.
            if self.switch_config.rollback_image and old_image:
                self.output.warning("New image unhealthy; rolling back to previous image.")
                # A rollback that fails its OWN health gate raises and leaves the bench halted, so
                # mark halted provisionally: only a rollback that returns is `rolled_back`.
                self._deploy_outcome = "halted"
                self.rollback(
                    old_image,
                    old_nginx_image,
                    restore_db_dumps=db_dumps if self.switch_config.rollback_db else None,
                    quiesced=dumps_quiesced,
                )
                self._deploy_outcome = "rolled_back"
                self._rollback_reason = "health_check_failed"
                raise DeployError(
                    f"Deploy of {new_image} failed health check (last answer: {last_answer}); "
                    f"rolled back to {old_image}.",
                )
            # The compose IS pinned to new_image and its containers are running it, so record that
            # before raising: `rollback()` already does, and skipping it here left `fm info` naming
            # the OLD image while docker ran the new one -- state is the rollback source of truth,
            # so a state that disagrees with reality misdirects whoever picks up the incident.
            self._deploy_outcome = "halted"
            self._record(new_image, "halted", nginx_image=new_nginx_image)
            text, suggestions = self._halted_no_park_message(
                f"Deploy of {new_image} failed its health check", old_image, maintenance
            )
            raise DeployError(text, suggestions=suggestions)
        nginx_started = True
        nginx_error: str | None = None
        if not do_rolling:
            nginx_started, nginx_error = self._ensure_nginx()
        if nginx_started:
            self.output.info("New containers are healthy")

        self._set_phase("finalize")
        self.output.change_head("Finalizing (install new apps, clear cache, resume workers, maintenance off)")
        try:
            self._refresh_apps_txt(new_image)
            self._install_new_apps()
            self._apply_config_merges()
            for site in self.sites:
                # Per site: the cache is keyed per schema, so a site whose cache still holds the
                # OLD image's doctype meta serves stale definitions under new code.
                try:
                    self._exec_frappe(f"{BENCH_BIN} --site {site} clear-cache")
                except Exception as e:
                    self.output.warning(f"{site}: clear-cache failed (continuing): {e}")
        except BaseException as exc:
            if self._schema_moved():
                # The new image is already live and healthy; a finishing-phase failure here still
                # parks rather than resuming workers into a half-finished finalize (B31).
                self._deploy_outcome = "halted"
                if isinstance(exc, KeyboardInterrupt):
                    self._report_parked()
                    raise
                raise self._unfinished_switch_error(exc) from exc
            # Unchanged: nothing to park, so resume workers and surface the failure as before the
            # finishing phase gained its own handler.
            self.resume_workers()
            raise
        self.resume_workers()
        # Switch hooks (post-restart): new container first, then host. The swap already
        # happened -- a failing post hook must not leave the site in maintenance or the deploy
        # unrecorded (B18: the deploy still committed, with the failed hook(s) on the record).
        hook_failed: list[str] = []
        hook_error: DeployError | None = None
        try:
            self._run_container_hook(self._switch_hook("after_restart"), "after_restart", new_image)
        except DeployError as e:
            hook_failed.append("after_restart")
            hook_error = e
        else:
            try:
                self._run_host_hook(self._switch_hook("after_restart", host=True), "host_after_restart", new_image)
            except DeployError as e:
                hook_failed.append("host_after_restart")
                hook_error = e
        if hook_failed:
            if maintenance or park_maintenance:
                try:
                    self.set_maintenance_mode(0)
                except Exception as e:
                    self.output.warning(
                        f"Could not clear Frappe's maintenance_mode for {self.site} ({e}); the site will refuse "
                        f"requests until it is unset. Run: fmx shell {self.bench.name} -c "
                        f"'bench --site {self.site} set-config -g maintenance_mode 0'"
                    )
            self._record(
                new_image, migrate_status, nginx_image=new_nginx_image, backups=db_dumps, hook_failed=hook_failed
            )
            # The image IS live and recorded -- the deploy committed; a failing post-restart hook
            # is surfaced but the outcome is success, not an abort.
            self._deploy_outcome = "succeeded"
            raise hook_error

        if maintenance or park_maintenance:
            self.set_maintenance_mode(0)

        self._record(new_image, migrate_status, nginx_image=new_nginx_image, backups=db_dumps)
        if not nginx_started:
            # The image IS live and recorded (same reasoning as the hook-failure branch above) --
            # only nginx is down, which "Deployed" would misreport as served.
            self._deploy_outcome = "succeeded"
            raise DeployError(
                f"Could not start nginx for {self.config.name}: {nginx_error}; the site is not being served.\n"
                f"  The new image is running; start nginx with: fmx start {self.config.name} (if that "
                f"reports a container name conflict, something is squatting on "
                f"fm__{self.config.name}__nginx -- remove it first: docker rm -f fm__{self.config.name}__nginx)"
            )
        self.output.effect(f"Deployed {new_image}", emoji_code=":rocket:")

        # Opt-in housekeeping: prune old releases only when the caller asked
        # (--keep N); never by default, and never failing a successful deploy.
        if prune_keep is not None:
            try:
                self.prune_releases(keep=prune_keep)
            except Exception as e:
                self.output.warning(f"Release prune failed (continuing): {e}")

    def rolling_restart(self) -> None:
        """Minimal-downtime web-tier recreate on the CURRENT image (`fm restart --rolling`).

        Same engine as the deploy swap, pointed at the running image: new frappe +
        nginx replicas come up alongside the old ones, health-gate, drain, rename
        back to canonical. No migrate, no hooks, no record -- nothing about the
        release changes, only the containers are fresh.
        """
        self._require_image_mode()
        image = self._current_deployed_image()
        if not image:
            raise DeployError("No deployed image recorded; bake and switch first (fmx bake, then fmx switch).")
        if not self._frappe_running():
            raise DeployError("Web tier is not running; use a plain start/restart instead of --rolling.")

        # The compose file must still agree with the record before being "refreshed" onto it:
        # a deploy/switch left mid-flight can leave the file pinned to a DIFFERENT image than
        # `deployments.current` (rendered for the new image but never recorded, or recorded but
        # never re-rendered after a crash). `_rolling_swap` below always targets the RECORDED
        # image, so proceeding here would silently throw away whatever the interrupted operation
        # had already put in the compose file instead of surfacing it.
        try:
            compose_image = self.compose.get_all_images().get(FRAPPE_SERVICE, {}).get("image")
        except Exception:
            compose_image = None
        if compose_image and compose_image != image:
            raise DeployError(
                f"The compose file is pinned to {compose_image}, not the recorded {image}: a deploy "
                "or switch was left mid-flight. --rolling would silently revert it to the recorded "
                "image; finish the switch with 'fmx switch', or replace the containers outright "
                "with 'fmx restart --recreate'."
            )
        if self._rolling_render_stuck():
            raise DeployError(
                f"An earlier rolling restart of {self.bench.name} was interrupted, and its web containers "
                "are still in the middle of the swap\n"
                f"  Fix it:  fmx start {self.bench.name}\n"
                f"  Then:    fmx restart {self.bench.name} --rolling"
            )

        nginx_image = self._resolve_nginx_image(image, self._current_deployed_nginx_image())
        snaps = self._snapshot_compose()
        self._fetch_image(image, nginx_image)
        self._rolling_swap(image, nginx_image, image, nginx_image, snaps)
        self.output.effect(f"Rolling restart complete on {image}", emoji_code=":arrows_counterclockwise:")

    def prune_releases(self, keep: int | None = None, dry_run: bool = False) -> dict:
        """Prune old releases: history rows, recorded DB-dump dirs, local images.

        History rows: keep the newest ``keep`` (default
        ``[switch] keep_releases``). Artifacts are refcounted
        separately: a recorded backup's ``deploy-*`` dir is deleted only when
        no kept row references it; an image -- app or nginx companion, each
        refcounted on its own -- is rmi'd (best-effort) only when none of a
        kept row, the protected set (current/previous app + nginx,
        apps_from, base_image) or another bench's config (current/previous,
        apps_from, base_image -- same scan `fmx delete --delete-baked-images`
        uses) references it. A neighbour whose config cannot be parsed stops
        ALL image removal for the run, never just that one image: an
        unreadable neighbour must never shrink what counts as in use.
        Invoked by ``fm prune``, or after a successful deploy/switch when
        ``--keep N`` was passed. ``dry_run`` only reports.
        """
        state = self.config.deployments
        summary: dict = {"entries": 0, "backups": [], "images": [], "kept": 0}
        if not state or not state.history:
            return summary

        # Resolved here, not read off `self.switch_config`: that attribute is set by
        # `_require_image_mode`, which only the deploy paths call, so `fm prune` reaching this
        # found it unset and died with an AttributeError on a NoneType.
        switch_config = self.config.switch or SwitchConfig()
        limit = switch_config.keep_releases if keep is None else keep
        protected = {
            image
            for image in (
                state.current.app_image if state.current else None,
                state.current.nginx_image if state.current else None,
                state.previous.app_image if state.previous else None,
                state.previous.nginx_image if state.previous else None,
                self.config.apps_from,
                getattr(self.config, "base_image", None),
            )
            if image
        }
        kept, pruned = plan_release_prune(state.history, limit)
        summary["kept"] = len(kept)
        if not pruned:
            return summary
        summary["entries"] = len(pruned)

        backups, pruned_images = plan_artifact_removal(kept, pruned, protected)
        for backup in backups:
            backup_dir = Path(backup).parent
            if backup_dir.name.startswith("deploy-") and backup_dir.exists():
                summary["backups"].append(str(backup_dir))

        neighbours = neighbour_in_use_images(self.bench.name, self.bench_path.parent)
        # An unreadable neighbour must never shrink what counts as in use (same rule
        # `fmx delete --delete-baked-images` applies): stop ALL image removal this run
        # rather than guess which of `pruned_images` is safe.
        summary["images"] = [] if neighbours is None else [image for image in pruned_images if image not in neighbours]

        if dry_run:
            return summary

        for backup_dir in summary["backups"]:
            shutil.rmtree(backup_dir, ignore_errors=True)
        removed_images = 0
        refused: list[str] = []
        for image in summary["images"]:
            try:
                self.docker.rmi(image, stream=False)
                removed_images += 1
            except DockerException as e:
                # Counted as pruned while docker refused it: an image still referenced by a
                # running container stays, and the disk the operator wanted back never comes.
                refused.append(image)
                self.logger.debug(f"rmi refused for {image}: {e}")

        state.history = kept
        self.config.deployments = state
        self.config.export_to_toml(self._config_path())
        self.output.effect(
            f"Pruned {summary['entries']} old release(s): {len(summary['backups'])} backup dir(s), "
            f"{removed_images} image(s); kept {summary['kept']}",
            emoji_code=":broom:",
        )
        if refused:
            self.output.warning(
                f"{len(refused)} image(s) could not be removed and are still on disk: {', '.join(refused)}"
            )
        return summary

    def rollback(
        self,
        previous_image: str,
        nginx_image: str | None = None,
        restore_db_dumps: dict[str, Path] | None = None,
        *,
        quiesced: bool = True,
    ) -> None:
        """INTERNAL health-gate recovery: re-pin to ``previous_image`` and recreate.

        Called only from ``deploy()`` when the new stack fails its health gate
        (``rollback_image``) -- deliberately minimal (no probe/hooks/backup/drain)
        because it runs mid-failure. User-facing rollback is ``fm switch
        --previous`` (the full pipeline pointed backwards). ``restore_db_dumps``
        (``rollback_db``) maps SITE to a dump, all imported BEFORE the swap --
        ``quiesced`` says whether the CALLER's own dump was taken with the page up
        (``[switch].maintenance`` ran one) or frappe not running; False only under
        ``maintenance = never``, where the site kept serving writes through the dump.
        ``nginx_image`` is ``previous_image``'s companion when the caller already knows it
        (``_deploy_impl`` always does); otherwise resolved the same way as everywhere else
        (see ``_resolve_nginx_image``).
        """
        self._require_image_mode()
        self.output.change_head(f"Rolling back to {previous_image}")
        nginx_image = self._resolve_nginx_image(previous_image, nginx_image)

        self._fetch_image(previous_image, nginx_image)

        self.docker_ops.render_image_compose(previous_image, nginx_image)
        self._pin_workers(previous_image, nginx_image)
        self._refresh_apps_txt(previous_image)

        if restore_db_dumps and not quiesced:
            self.output.warning(
                "Restoring dumps taken under \\[switch].maintenance = never: the site kept serving "
                "writes while they were captured, so this restore may not undo everything written "
                "since the dump.",
            )
        for site, dump in (restore_db_dumps or {}).items():
            # Declining the DB import is a decision about someone else's database, not a reason
            # to leave the bench on the image that just failed its health gate. The image
            # rollback continues either way, and one site's decline does not stop the rest.
            try:
                self._restore_db(site, dump)
            except RestoreNotConfirmed as declined:
                self.output.warning(str(declined))

        self.docker.compose.up(services=[], detach=True, pull="never", stream=False)

        if not self._health_check():
            # The compose IS pinned to previous_image at this point; record reality
            # so deployments matches what a later `compose up` would run.
            self._record(previous_image, "rollback", nginx_image=nginx_image)
            # Maintenance mode is deliberately LEFT ON and the worker containers deliberately
            # left DOWN (job processing stays suspended): fm cannot tell a slow boot from a
            # broken one, and serving a half-migrated site -- or letting queued jobs run against
            # it -- is worse than a 503. What was missing is the way out -- this raise skips the
            # `_up_workers`/clear below, so the site stayed 503 with nothing naming the command
            # that ends it, on a bench whose containers may simply have been slower than the gate.
            raise DeployError(
                f"Rollback to {previous_image} failed health check (last answer: "
                f"{self._health_check_answer_text()}); bench halted on {previous_image} "
                f"with maintenance mode ON and worker containers DOWN, so the site serves 503 "
                "and no background job runs until you clear it.",
                suggestions=[
                    f"Check the containers: 'fmx logs {self.config.name}'",
                    f"If they are healthy, clear it: fmx shell {self.config.name} -c "
                    f"'{BENCH_BIN} --site {self.site} set-config -g maintenance_mode 0'",
                ],
            )
        self._up_workers()
        self._ensure_nginx()

        self.resume_workers()
        try:
            self.set_maintenance_mode(0)
        except Exception as e:
            self.output.warning(f"Could not clear maintenance mode (continuing): {e}")

        self._record(previous_image, "rollback", nginx_image=nginx_image)
        state = self.config.deployments
        if state and state.previous:
            self.output.print(
                f"Previous image is now {state.previous.app_image} -- running `fmx rollback` again would re-deploy it",
                emoji_code=":information:",
            )
        self.output.effect(f"Rolled back to {previous_image}", emoji_code=":rewind:")
