"""The quiet things a bench can be left holding after a kill -9 or a crash releases its lock
without undoing what the dead command started: background jobs still paused, Frappe's own
maintenance page still up, its scheduler still paused, or containers a crash left out of step
with their compose file. None of the four self-heals, so every bench-mutating command checks
once, right after it takes the bench lock, and reports what it finds without touching any of it.

A PARKED bench (``deployments.in_progress``, see ``deploy_progress.py``) skips the jobs,
maintenance and scheduler checks: there all three are deliberate, and `fmx switch` -- not this
module -- owns clearing them. Container drift is checked regardless of lock or parked state: it
needs neither gate, and the next `compose up` (plain `fmx restart`, or `--recreate`) fixes it as a
side effect.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from frappe_manager import BENCH_PYTHON, COMMON_SITE_CONFIG_FILE, CONTAINER_BENCH_DIR, CONTAINER_SITES_DIR
from frappe_manager.logger import get_logger
from frappe_manager.site_manager.bench_config import read_default_site, read_sites_on_disk, resolve_primary_site
from frappe_manager.utils.process_lock import acquire, bench_lock_path
from frappe_manager.utils.site import host_bench_dir

_FRAPPE_SERVICE = "frappe"

# `rq.suspension.WORKERS_SUSPENDED`: a plain existence key, not a value to compare. Read from
# INSIDE the frappe container rather than by connecting to redis from the host, because its venv
# is the one place `redis-py` is guaranteed installed, and `common_site_config.json`'s
# `redis_queue` already resolves fm's own container and an external `[redis].queue` the same way.
_RQ_SUSPENDED_SCRIPT = (
    "import json,sys\n"
    "try:\n"
    "    import redis\n"
    f"    cfg = json.load(open('{CONTAINER_SITES_DIR}/{COMMON_SITE_CONFIG_FILE}'))\n"
    "    url = cfg.get('redis_queue')\n"
    "    sys.exit(0 if (url and redis.from_url(url).exists('rq:suspended')) else 1)\n"
    "except Exception:\n"
    "    sys.exit(1)\n"
)


@dataclass
class BenchLeftovers:
    """One bench's leftover facts, computed independently and never raising -- see
    :func:`check_leftovers`."""

    parked: bool = False
    jobs_paused: bool = False
    maintenance_on: bool = False
    # Frappe's `pause_scheduler` config key -- distinct from `jobs_paused` (RQ's own
    # `rq:suspended` redis key). A killed restart/update/apps-add/stop can leave this at 1 with
    # nothing holding the bench's lock to show for it: `maintenance_mode` alone already stops the
    # scheduler, so an operator checking only the maintenance page would see it clear and assume
    # jobs are running again.
    scheduler_paused: bool = False
    # project label ("bench"/"workers"/"admin_tools") -> drifted service names.
    mismatched: dict[str, list[str]] = field(default_factory=dict)

    @property
    def mismatched_services(self) -> list[str]:
        return [svc for services in self.mismatched.values() for svc in services]

    @property
    def any(self) -> bool:
        return self.jobs_paused or self.maintenance_on or self.scheduler_paused or bool(self.mismatched)


def _bench_name(bench) -> str:
    return getattr(bench, "name", None) or getattr(bench, "bench_name", "") or ""


def _bench_path(bench) -> Path | None:
    path = getattr(bench, "path", None) or getattr(bench, "bench_path", None)
    return Path(path) if path else None


def _is_parked(bench) -> bool:
    config = getattr(bench, "bench_config", None)
    deployments = getattr(config, "deployments", None) if config is not None else None
    return getattr(deployments, "in_progress", None) is not None


def _jobs_recorded_pause(bench) -> bool:
    """Whether `[jobs].paused_at` is set -- a deliberate `fmx jobs pause`, not a leftover. Checked
    independently of `_is_parked`: the two can coexist, and neither implies the other.
    """
    config = getattr(bench, "bench_config", None)
    jobs = getattr(config, "jobs", None) if config is not None else None
    return bool(getattr(jobs, "paused_at", None))


def _primary_site(bench) -> str | None:
    config = getattr(bench, "bench_config", None)
    bench_path = _bench_path(bench)
    if config is None or bench_path is None:
        return None
    sites = config.site_names if config.sites else []
    if not sites:
        return None
    return resolve_primary_site(
        config.name, config.sites, read_default_site(bench_path), read_sites_on_disk(bench_path)
    )


def _jobs_suspended(bench) -> bool:
    docker_client = getattr(bench, "docker_client", None)
    compose = getattr(docker_client, "compose", None) if docker_client is not None else None
    if compose is None:
        return False
    inner = f"{BENCH_PYTHON} -c {shlex.quote(_RQ_SUSPENDED_SCRIPT)}"
    command = f"sh -c {shlex.quote(inner)}"
    try:
        compose.exec(service=_FRAPPE_SERVICE, command=command, user="frappe", workdir=CONTAINER_BENCH_DIR, stream=False)
    except Exception:
        return False
    else:
        return True


def _common_site_config(bench) -> dict:
    """`common_site_config.json`, read once and shared by every flag that lives in it
    (`maintenance_mode`, `pause_scheduler`) -- one file read instead of one per flag."""
    bench_path = _bench_path(bench)
    if bench_path is None:
        return {}
    path = host_bench_dir(bench_path) / "sites" / COMMON_SITE_CONFIG_FILE
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _maintenance_mode_on(config: dict) -> bool:
    return bool(config.get("maintenance_mode"))


def _scheduler_paused_on(config: dict) -> bool:
    """Whether Frappe's `pause_scheduler` is set with no fmx command holding the bench's lock to
    account for it -- the stray this leaves behind is `set_scheduler_paused`'s own docstring
    describes, consumed here rather than re-derived: a plain config key, read the same way
    `maintenance_mode` already is."""
    return bool(config.get("pause_scheduler"))


def _compose_projects(bench) -> list[tuple[str, object, object]]:
    projects: list[tuple[str, object, object]] = []
    cfm = getattr(bench, "compose_file_manager", None)
    docker_client = getattr(bench, "docker_client", None)
    if cfm is not None and docker_client is not None:
        projects.append(("bench", cfm, docker_client))
    for label, attr in (("workers", "workers"), ("admin_tools", "admin_tools")):
        sub = getattr(bench, attr, None)
        if sub is None:
            continue
        sub_cfm = getattr(sub, "compose_file_manager", None)
        sub_docker_client = getattr(sub, "docker_client", None)
        if sub_cfm is not None and sub_docker_client is not None:
            projects.append((label, sub_cfm, sub_docker_client))
    return projects


def _drifted_in_project(cfm, docker_client) -> list[str]:
    if not cfm.exists():
        return []
    container_names: dict = cfm.get_container_names()
    if not container_names:
        return []
    desired = docker_client.compose.config_hash()
    if not desired:
        return []
    labels = docker_client.container_labels(list(container_names.values()))
    drifted = []
    for service, container in container_names.items():
        want = desired.get(service)
        have = (labels.get(container) or {}).get("com.docker.compose.config-hash")
        if want and have and want != have:
            drifted.append(service)
    return drifted


def _drifted_services_by_project(bench) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for label, cfm, docker_client in _compose_projects(bench):
        try:
            drifted = _drifted_in_project(cfm, docker_client)
        except Exception as e:
            get_logger(component="leftovers").debug(f"container drift check failed for {label}: {e}")
            continue
        if drifted:
            result[label] = drifted
    return result


def mismatched_containers(bench) -> list[str]:
    """Service names (across the bench's main, workers and admin-tools compose projects) whose
    running container drifted from what the compose file currently says. No lock or parked
    awareness at all -- safe to call any time, for any reason.
    """
    try:
        return [svc for services in _drifted_services_by_project(bench).values() for svc in services]
    except Exception as e:
        get_logger(component="leftovers").warning(f"container drift check failed for {_bench_name(bench)}: {e}")
        return []


def _lock_free_for_check(bench_name: str, lock_held_by_caller: bool) -> bool:
    """Whether the jobs/maintenance checks may run: either the CALLER already holds this bench's
    lock (the command-layer hook, right after its own exclusive acquire -- by flock's own
    exclusivity guarantee nobody else can be holding it, so there is nothing to probe), or a
    probe SHARED grip succeeds (a quick reader like `fm info`/`fm list`, which holds nothing of
    its own; a failed probe means some other command is actively running and already owns
    whatever it finds, not a stale leftover).
    """
    if lock_held_by_caller:
        return True
    if not bench_name:
        return False
    handle = acquire(bench_lock_path(bench_name), exclusive=False)
    if handle is None:
        return False
    handle.close()
    return True


def check_leftovers(bench, *, lock_held_by_caller: bool = False) -> BenchLeftovers:
    """Every leftover fact for ``bench``, in one call. Never raises: any failure in any one
    check degrades that check to "nothing found" rather than taking the caller down with it.
    """
    try:
        parked = _is_parked(bench)
    except Exception:
        parked = False

    mismatched = _drifted_services_by_project(bench)

    jobs_paused = False
    maintenance_on = False
    scheduler_paused = False
    recorded_pause = _jobs_recorded_pause(bench)
    if not parked:
        try:
            if _lock_free_for_check(_bench_name(bench), lock_held_by_caller):
                if not recorded_pause:
                    jobs_paused = _jobs_suspended(bench)
                common_config = _common_site_config(bench)
                maintenance_on = _maintenance_mode_on(common_config)
                scheduler_paused = _scheduler_paused_on(common_config)
        except Exception as e:
            get_logger(component="leftovers").warning(f"leftovers check failed for {_bench_name(bench)}: {e}")

    return BenchLeftovers(
        parked=parked,
        jobs_paused=jobs_paused,
        maintenance_on=maintenance_on,
        scheduler_paused=scheduler_paused,
        mismatched=mismatched,
    )


def mismatch_label(mismatched: dict[str, list[str]]) -> str:
    """A short parenthetical naming WHICH compose project drifted, when it was only one --
    ``" (worker image)"`` is by far the common case, a drifted `--recreate` interrupted mid-run.
    Blank for a bench-main or mixed drift, where one label would misname the rest.
    """
    projects = set(mismatched)
    if projects == {"workers"}:
        return " (worker image)"
    if projects == {"bench"}:
        return " (image)"
    if projects == {"admin_tools"}:
        return " (admin tools)"
    return ""


def warn(bench, output, leftovers: BenchLeftovers) -> None:
    """Print the ``⚠`` blocks for whatever ``leftovers`` found. A parked bench prints none of
    these -- its own unfinished-switch warning (``deploy_progress.unfinished_switch_warning``)
    already says so, elsewhere.
    """
    bench_name = _bench_name(bench)
    if leftovers.jobs_paused:
        output.warning(
            f"Background jobs on {bench_name} are paused, and no fmx command is running on it.\n"
            "  Nothing is being processed: emails, scheduled jobs, backups.\n"
            f"  Resume them: fmx jobs resume {bench_name}"
        )
    if leftovers.maintenance_on:
        site = _primary_site(bench) or bench_name
        output.warning(
            f"Maintenance mode is on for {bench_name}, and no fmx command set it in this run.\n"
            "  Visitors see the maintenance page.\n"
            f"  Turn it off: fmx shell {bench_name} -c 'bench --site {site} set-config -g maintenance_mode 0'"
        )
    if leftovers.scheduler_paused:
        site = _primary_site(bench) or bench_name
        output.warning(
            f"The scheduler is paused for {bench_name}, and no fmx command holds its lock.\n"
            "  Scheduled jobs (emails, backups, reports) are not running.\n"
            f"  Resume it: fmx shell {bench_name} -c 'bench --site {site} set-config -g pause_scheduler 0'"
        )
    if leftovers.mismatched:
        count = len(leftovers.mismatched_services)
        label = mismatch_label(leftovers.mismatched)
        output.warning(
            f"{count} container(s) on {bench_name} do not match their compose file{label}.\n"
            f"  Apply it: fmx restart {bench_name} --recreate"
        )


def check_and_warn(bench, output, *, lock_held_by_caller: bool = False) -> BenchLeftovers:
    """``check_leftovers`` + ``warn`` in one call -- what the command-layer hook uses."""
    leftovers = check_leftovers(bench, lock_held_by_caller=lock_held_by_caller)
    warn(bench, output, leftovers)
    return leftovers
