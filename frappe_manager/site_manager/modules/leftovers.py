"""The quiet things a bench can be left holding after a kill -9 or a crash releases its lock
without undoing what the dead command started: background jobs still paused, Frappe's own
maintenance page still up, its scheduler still paused, containers a crash left out of step with
their compose file, or fmx's OWN nginx maintenance page left up by a migration that never got to
lower it. The first four self-heal in nothing and are only ever reported, because each could be
an operator's own deliberate state; the last is different -- a `.fm-migrate-was-running` marker
still on disk is written proof fmx itself raised that page, so once the bench answers again this
module repairs it rather than just naming the command (`_maintenance_abandoned`,
`clear_abandoned_maintenance_page`). Every bench-mutating command checks once, right after it
takes the bench lock.

A PARKED bench (``deployments.in_progress``, see ``deploy_progress.py``) skips the jobs,
maintenance and scheduler checks: there all three are deliberate, and `fmx switch` -- not this
module -- owns clearing them. Container drift is checked regardless of lock or parked state: it
needs neither gate, and the next `compose up` (plain `fmx restart`, or `--recreate`) fixes it as a
side effect.
"""

from __future__ import annotations

import copy
import json
import re
import shlex
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import run

from frappe_manager import BENCH_PYTHON, CLI_SERVICES_DIRECTORY, COMMON_SITE_CONFIG_FILE, CONTAINER_BENCH_DIR, CONTAINER_SITES_DIR
from frappe_manager.docker.compose_file import yaml as _compose_yaml
from frappe_manager.logger import get_logger
from frappe_manager.site_manager.bench_config import (
    FMBenchEnvType,
    read_default_site,
    read_sites_on_disk,
    resolve_primary_site,
)
from frappe_manager.utils.helpers import represent_null_empty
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

# RQ's own `StartedJobRegistry` -- one `rq:wip:<queue>` sorted set per queue, member score the
# UTC deadline a job's heartbeat must renew past before RQ's OWN `clean_registries` (a live
# worker's first loop iteration, then every ~10 min) decides it was abandoned and fails or
# retries it. `-inf` to `now()` is exactly the slice `clean_registries` is about to act on next;
# fmx only counts it, it never calls RQ's job-fail API itself.
_RQ_STALE_STARTED_SCRIPT = (
    "import json,time,sys\n"
    "try:\n"
    "    import redis\n"
    f"    cfg = json.load(open('{CONTAINER_SITES_DIR}/{COMMON_SITE_CONFIG_FILE}'))\n"
    "    url = cfg.get('redis_queue')\n"
    "    r = redis.from_url(url)\n"
    "    print(sum(r.zcount(k, '-inf', time.time()) for k in r.scan_iter('rq:wip:*')) if url else 0)\n"
    "except Exception:\n"
    "    print(0)\n"
)


@dataclass
class BenchLeftovers:
    """One bench's leftover facts, computed independently and never raising -- see
    :func:`check_leftovers`."""

    parked: bool = False
    jobs_paused_untracked: bool = False
    maintenance_on: bool = False
    # Frappe's `pause_scheduler` config key -- distinct from `jobs_paused_untracked` (RQ's own
    # `rq:suspended` redis key). A killed restart/update/apps-add/stop can leave this at 1 with
    # nothing holding the bench's lock to show for it: `maintenance_mode` alone already stops the
    # scheduler, so an operator checking only the maintenance page would see it clear and assume
    # jobs are running again.
    scheduler_paused: bool = False
    # True only when fmx holds WRITTEN PROOF this exact page is its own and stale: a
    # `.fm-migrate-was-running` marker left by an interrupted migration, still unconsumed, on a
    # bench that is running again (`_maintenance_abandoned`). Unlike `maintenance_on` (a bare
    # fact an operator may have set on purpose), this one is repaired automatically rather than
    # just reported -- see `check_and_warn` -- because nothing else ever proves authorship of a
    # page this precisely, and every second it stays up is an outage of a healthy bench.
    maintenance_abandoned: bool = False
    # project label ("bench"/"workers"/"admin_tools") -> drifted service names.
    mismatched: dict[str, list[str]] = field(default_factory=dict)
    # (web version, workers version) when a running web process and a running worker process
    # are actually on DIFFERENT Pythons -- the split `fmx update --python` killed between its
    # web restart and its worker restart leaves, see `_python_runtime_split`.
    python_split: tuple[str, str] | None = None
    # RQ's StartedJobRegistry entries already past their own heartbeat deadline -- what a
    # kill -9 mid job leaves until RQ's own `clean_registries` fails or retries them, not
    # something fmx does on its behalf. Only checked while the bench is running and
    # lock-free, since the redis-queue container is itself down while stopped, even though
    # the leftover it reports happened during that downtime.
    stale_started_jobs: int = 0
    # The command that would start it ("restart" or "migrate"), or None when something is
    # running it. `common_site_config.json` naming fmx as the flow daemon's manager with no
    # supervisor program rendered means NOTHING runs it: the key is what stops Frappe forking
    # its own copy. Which command depends on whether the `fm-flow` volume is there, since a
    # restart never adds one -- see `_flow_server_unmanaged`.
    flow_server_unmanaged: str | None = None

    @property
    def mismatched_services(self) -> list[str]:
        return [svc for services in self.mismatched.values() for svc in services]

    @property
    def any(self) -> bool:
        return (
            self.jobs_paused_untracked
            or self.maintenance_on
            or self.maintenance_abandoned
            or self.scheduler_paused
            or bool(self.mismatched)
            or bool(self.python_split)
            or bool(self.stale_started_jobs)
            or bool(self.flow_server_unmanaged)
        )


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


def _web_reload_command(bench) -> str:
    """The `supervisorctl` call that makes the running web process see a config write
    immediately, instead of waiting out Frappe's own 60s per-worker cache (measured 58-59s) --
    built from the SAME constants `deploy_orchestrator._reload_frappe_web` uses for its own
    reload after a deploy, so the two cannot drift apart. Dev's werkzeug server does not survive
    a HUP (`autorestart=false` there would leave it dead), so it gets a plain supervisor
    restart; prod's gunicorn master takes a graceful HUP instead.

    Imported here, not at module level: `deploy_orchestrator` reaches back through
    `services_manager.database_service_manager` to this package's own `__init__`, and a
    top-level import of it from here is circular on the real CLI's import order.
    """
    from frappe_manager.site_manager.modules.deploy_orchestrator import (
        DEV_WEB_SUPERVISOR_GROUP,
        DEV_WEB_SUPERVISOR_PROGRAM,
        PROD_WEB_SUPERVISOR_PROGRAM,
        SUPERVISORD_CONF,
    )

    config = getattr(bench, "bench_config", None)
    if getattr(config, "environment_type", None) == FMBenchEnvType.dev:
        return f"supervisorctl -c {SUPERVISORD_CONF} restart {DEV_WEB_SUPERVISOR_GROUP}:{DEV_WEB_SUPERVISOR_PROGRAM}"
    return f"supervisorctl -c {SUPERVISORD_CONF} signal HUP {PROD_WEB_SUPERVISOR_PROGRAM}"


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


def _stale_started_job_count(bench) -> int:
    """Count only -- fmx never calls RQ's own job-fail API; `clean_registries` already runs
    this cleanup from inside the worker's own loop. Any failure or non-match reads as 0, the
    same "nothing found" convention as `_running_python_version`.
    """
    docker_client = getattr(bench, "docker_client", None)
    compose = getattr(docker_client, "compose", None) if docker_client is not None else None
    if compose is None:
        return 0
    inner = f"{BENCH_PYTHON} -c {shlex.quote(_RQ_STALE_STARTED_SCRIPT)}"
    command = f"sh -c {shlex.quote(inner)}"
    try:
        result = compose.exec(service=_FRAPPE_SERVICE, command=command, user="frappe", workdir=CONTAINER_BENCH_DIR, stream=False)
    except Exception:
        return 0
    if not result or getattr(result, "exit_code", 1) != 0:
        return 0
    match = re.search(r"(\d+)", " ".join(result.combined))
    return int(match.group(1)) if match else 0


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


def _flow_server_unmanaged(bench, config: dict) -> str | None:
    """Why nothing runs the flow daemon, as the command that would fix it, or None when fine.

    `flow_server_manager: "supervisor"` is a promise TO FRAPPE: it is the key that stops
    frappe's own after_install/after_migrate hook forking its copy. The promise is kept by a
    supervisor program rendered into the bench's split confs. When the key is there and the
    program is not, nothing runs the daemon at all -- measured on a bench upgraded to Frappe 16
    whose confs were written before the program existed: the key set, no `flow-server` program
    in any conf, zero flow processes, and no error anywhere, because every part did as it was
    told.

    Two answers, because two different things are missing and only one of them a restart fixes.
    `fm-flow` is a volume mounted over the daemon's own runtime directory, and compose
    generation applies env, labels and users onto the file already on disk -- it never
    re-renders from the template, which is what preserves a pinned subnet and anything else set
    earlier. So a restart renders the PROGRAM and never adds the VOLUME, and on macOS a daemon
    started without it crash-loops (B262: that bind mount is virtiofs, where the daemon's chmod
    of its own socket fails). Only `fmx migrate` adds it, alongside the program, so a bench
    missing the volume is told to migrate rather than restart.

    Host files only, no container exec, so it costs the same as the config flags beside it. The
    program is searched across every `*.fm.supervisor.conf` rather than one named file, because
    it has moved between files once already (its own `flow-server.*` conf, now the frappe
    service's `web.*`), and this asks whether ANY loaded conf runs it.
    """
    if config.get("flow_server_manager") != "supervisor":
        return None
    bench_path = _bench_path(bench)
    if bench_path is None:
        return None
    config_dir = host_bench_dir(bench_path) / "config"
    try:
        if any("flow-server" in conf.read_text() for conf in config_dir.glob("*.fm.supervisor.conf")):
            return None
    except Exception:
        return None
    return "restart" if _flow_volume_mounted(bench) else "migrate"


def _flow_volume_mounted(bench) -> bool:
    """Whether the bench's compose mounts `fm-flow` over the daemon's runtime directory."""
    try:
        compose = Path(bench.compose_file_manager.compose_path).read_text()
    except Exception:
        return True
    return "fm-flow:" in compose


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


# A rolling swap's surviving container was created from the ROLLING render -- `container_name`
# stripped off the scaled service so `compose up --scale` would accept it (`remove_container_name`,
# bench_docker.py's `render_image_compose`) -- while the canonical file that follows restores it.
# `container_name` is itself part of what `config-hash` is computed over, so that survivor's label
# never matches the canonical hash again, on every later check, forever: not drift, just the
# wrong reference hash. `_rolling_config_hash` renders the OTHER shape compose would have hashed,
# into a throwaway file (the real compose file and ``cfm.yml`` are never written to), so a
# survivor matching it is recognized as current rather than flagged.
def _rolling_config_hash(cfm, docker_client) -> dict[str, str]:
    """``{service: hash}`` docker compose would assign if every service's ``container_name``
    were stripped first. Empty on any failure or when nothing had a ``container_name`` to
    strip -- same never-raises contract as ``config_hash``.

    The scratch file lives in a tempdir, not next to the real compose file, so image-runtime
    benches' relative bind mounts (``./workspace/...``) would otherwise resolve against the
    tempdir instead of the bench directory and never hash the same as the real container again --
    ``--project-directory`` pins compose back to the real directory for this render too.
    """
    try:
        scratch = copy.deepcopy(cfm.yml)
        services_map = scratch.get("services") or {}
        stripped = False
        for service in services_map.values():
            if isinstance(service, dict) and service.pop("container_name", None) is not None:
                stripped = True
        if not stripped:
            return {}
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch_path = Path(tmp_dir) / cfm.compose_path.name
            with scratch_path.open("w") as f:
                _compose_yaml.dump(scratch, f, transform=represent_null_empty)
            real_path = cfm.compose_path.as_posix()
            cmd = [scratch_path.as_posix() if part == real_path else part for part in docker_client.docker_compose_cmd]
            project_dir = cfm.compose_path.parent.as_posix()
            result = run(  # noqa: S603
                [*cmd, "--project-directory", project_dir, "config", "--hash", "*"], capture_output=True, check=False
            )
    except Exception:
        return {}
    if result.returncode != 0:
        return {}
    hashes: dict[str, str] = {}
    for line in result.stdout.decode(errors="replace").splitlines():
        name, _, value = line.strip().partition(" ")
        if name and value:
            hashes[name] = value
    return hashes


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
    mismatched = []
    for service, container in container_names.items():
        want = desired.get(service)
        have = (labels.get(container) or {}).get("com.docker.compose.config-hash")
        if want and have and have != want:
            mismatched.append((service, have))
    if not mismatched:
        return []
    # Rendered only on a mismatch: it costs a second `compose config`, and a healthy bench never needs it.
    rolling_desired = _rolling_config_hash(cfm, docker_client.compose)
    return [service for service, have in mismatched if rolling_desired.get(service) != have]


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


# Re-executes the exact file a running process already loaded, bypassing whatever `python` on
# PATH (or `.uv/python-default`) resolves to right NOW -- which a kill mid `fmx update --python`
# can leave pointing at a DIFFERENT interpreter than the process still has mapped into memory
# (see `restore_venv_backup`). `/proc/<pid>/exe` names the real binary no matter what the
# symlinks say afterward; scanning for it is one `docker exec`, no `supervisorctl` parsing.
# `env/bin/python` is itself a symlink (`uv venv` links the interpreter, copies only
# site-packages) -- `/proc/<pid>/exe` already resolves through it to the REAL installed
# interpreter under `.uv/python/cpython-*`, which is what gets matched here. NOT a bare
# `*/bin/python3*`: every fm container also runs supervisord itself under the SYSTEM
# `/usr/bin/python3`, at a lower pid than the bench's own process, which a looser pattern
# matches first and reports forever (measured on alok -- the loose pattern returned
# supervisord's own 3.10.12 instead of the bench's 3.14.2).
_PYTHON_EXE_SCAN_SCRIPT = (
    'for p in /proc/[0-9]*/exe; do '
    'e=$(readlink -f "$p" 2>/dev/null) || continue; '
    f'case "$e" in {CONTAINER_BENCH_DIR}/.uv/python/cpython-*) "$e" --version 2>&1; exit 0;; esac; '
    'done; exit 1'
)


def _running_python_version(docker_client, service: str) -> str | None:
    """The version the ``service`` container's own running process actually has loaded --
    ``None`` on any error, including no match found. Never raises.
    """
    compose = getattr(docker_client, "compose", None)
    if compose is None:
        return None
    command = f"sh -c {shlex.quote(_PYTHON_EXE_SCAN_SCRIPT)}"
    try:
        result = compose.exec(service=service, command=command, user="frappe", workdir=CONTAINER_BENCH_DIR, stream=False)
    except Exception:
        return None
    if not result or getattr(result, "exit_code", 1) != 0:
        return None
    match = re.search(r"(\d+\.\d+\.\d+)", " ".join(result.combined))
    return match.group(1) if match else None


# `restart_workers_containers_services` restarts `schedule` -- in the bench's OWN compose
# project (`docker-compose.yml`, alongside `frappe`/`nginx`/`socketio`), NOT the separate
# `workers` one -- together with whatever `docker-compose.workers.yml` defines
# (short-worker/long-worker/custom named queues). Either side moving (or not) is the same
# batch, so `schedule` is checked FIRST: every worker-touching bench has exactly one, where the
# separate workers project is optional and can be empty (`--bench-only`, no queues configured).
def _workers_probe_target(bench) -> tuple[str, object] | None:
    """One representative worker-tier (service name, docker client) pair -- checking every
    worker container would no longer be the "one exec" this check promises, and one
    representative is enough to catch the split: a killed `fmx update` restarts workers as one
    batch, so either all of them moved or none did.
    """
    cfm = getattr(bench, "compose_file_manager", None)
    docker_client = getattr(bench, "docker_client", None)
    if cfm is not None and docker_client is not None:
        try:
            names = cfm.get_container_names()
        except Exception:
            names = {}
        if "schedule" in names:
            return "schedule", docker_client

    sub = getattr(bench, "workers", None)
    if sub is None:
        return None
    sub_cfm = getattr(sub, "compose_file_manager", None)
    sub_docker_client = getattr(sub, "docker_client", None)
    if sub_cfm is None or sub_docker_client is None:
        return None
    try:
        sub_names = sub_cfm.get_container_names()
    except Exception:
        return None
    if not sub_names:
        return None
    return sorted(sub_names)[0], sub_docker_client


def _python_runtime_split(bench) -> tuple[str, str] | None:
    """``(web version, workers version)`` when a running web process and a running worker
    process are actually on DIFFERENT Pythons -- the exact signature a `fmx update --python`
    killed between its web restart and its worker restart leaves (see `frappe_manager.commands.
    update._setup_runtime`). ``None`` whenever there is nothing to report: the bench pins no
    `python_version` to diverge from, no worker tier exists, or EITHER read fails -- a probe that
    cannot tell is not evidence, unlike every other leftover this module checks.
    """
    config = getattr(bench, "bench_config", None)
    required = getattr(config, "python_version", None) if config is not None else None
    if not required:
        return None
    docker_client = getattr(bench, "docker_client", None)
    if docker_client is None:
        return None
    target = _workers_probe_target(bench)
    if target is None:
        return None
    workers_service, workers_docker_client = target
    web_version = _running_python_version(docker_client, _FRAPPE_SERVICE)
    workers_version = _running_python_version(workers_docker_client, workers_service)
    if web_version is None or workers_version is None:
        return None
    if web_version.rsplit(".", 1)[0] == workers_version.rsplit(".", 1)[0]:
        return None
    return web_version, workers_version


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


def _maintenance_abandoned(bench) -> bool:
    """True only when a stranded nginx maintenance page is PROVABLY fmx's own and stale, not an
    operator's -- the join the module docstring promises:

    1. a maintenance fragment is actually active for one of the bench's domains (``conf_state``);
    2. a `.fm-migrate-was-running` marker is STILL on disk for this bench, unconsumed -- the
       exact fact `migration_guard` requires to be true (bench running) before it ever raises a
       page, and which only a migration that reached this bench and never finished leaves behind
       (a clean run's own retry consumes it, see `migration_base.migrate_benches`);
    3. the bench answers again right now.

    Any one of the three missing and this returns False: no fragment is nothing to clear; a
    marker with the bench still down is a halted run, correctly left up (``warn`` below still
    names the command); no marker at all is an operator's own page, or anything else, and must
    never be touched -- that is the rule this whole function exists to never weaken.
    """
    if not getattr(bench, "running", False):
        return False
    path = _bench_path(bench)
    name = _bench_name(bench)
    if path is None or not name:
        return False

    from frappe_manager.migration_manager.migration_helpers import bench_was_running_marker

    if bench_was_running_marker(path) is not True:
        return False

    from frappe_manager.commands.maintenance._helpers import _bench_domains, conf_state
    from frappe_manager.services_manager.proxy_dropins import ProxyDropins

    domains, _domain_ssl, _all = _bench_domains(name)
    if not domains:
        return False
    dropins = ProxyDropins.for_services_path(CLI_SERVICES_DIRECTORY)
    return any(conf_state(dropins, domain) for domain in domains)


def clear_abandoned_maintenance_page(bench_name: str, output) -> list[str]:
    """The mechanical half of repairing `_maintenance_abandoned`'s finding: drop the fragment
    and reload once, exactly `fmx maintenance disable` would. Callers (`check_and_warn` below,
    and a retried migration's own success path in `migration_base.migrate_benches`) have already
    proven this page is fmx's own and stale; this function re-checks `conf_state` itself rather
    than trust that, so calling it on a bench with nothing active is always a safe no-op.
    """
    from frappe_manager.commands.maintenance._helpers import _bench_domains, clear_maintenance_fragments
    from frappe_manager.services_manager.proxy_dropins import ProxyDropins
    from frappe_manager.services_manager.services import ServicesManager

    services = ServicesManager(output_handler=output)
    services.init()
    domains, _domain_ssl, _all = _bench_domains(bench_name)
    dropins = ProxyDropins.for_services_path(services.path)
    disabled = clear_maintenance_fragments(dropins, domains)
    if disabled:
        services.nginx_controller.reload()
        output.effect(
            f"Cleared fmx's own abandoned maintenance page for {bench_name} "
            f"(left by an interrupted migration, bench is healthy now): {', '.join(disabled)}"
        )
    return disabled


def check_leftovers(bench, *, lock_held_by_caller: bool = False, check_python: bool = True) -> BenchLeftovers:
    """Every leftover fact for ``bench``, in one call. Never raises: any failure in any one
    check degrades that check to "nothing found" rather than taking the caller down with it.

    ``check_python=False`` skips the Python split check: it costs two container execs, which
    `fmx list` would pay once per bench for a state only a killed `update --python` leaves.
    """
    try:
        parked = _is_parked(bench)
    except Exception:
        parked = False

    mismatched = _drifted_services_by_project(bench)

    jobs_paused_untracked = False
    maintenance_on = False
    maintenance_abandoned = False
    scheduler_paused = False
    stale_started_jobs = 0
    python_split = None
    flow_server_unmanaged = None
    recorded_pause = _jobs_recorded_pause(bench)
    if not parked:
        try:
            if _lock_free_for_check(_bench_name(bench), lock_held_by_caller):
                if not recorded_pause:
                    jobs_paused_untracked = _jobs_suspended(bench)
                stale_started_jobs = _stale_started_job_count(bench)
                common_config = _common_site_config(bench)
                maintenance_on = _maintenance_mode_on(common_config)
                scheduler_paused = _scheduler_paused_on(common_config)
                maintenance_abandoned = _maintenance_abandoned(bench)
                flow_server_unmanaged = _flow_server_unmanaged(bench, common_config)
        except Exception as e:
            get_logger(component="leftovers").warning(f"leftovers check failed for {_bench_name(bench)}: {e}")
        if check_python:
            try:
                python_split = _python_runtime_split(bench)
            except Exception as e:
                get_logger(component="leftovers").debug(f"python runtime split check failed for {_bench_name(bench)}: {e}")

    return BenchLeftovers(
        parked=parked,
        jobs_paused_untracked=jobs_paused_untracked,
        maintenance_on=maintenance_on,
        maintenance_abandoned=maintenance_abandoned,
        scheduler_paused=scheduler_paused,
        mismatched=mismatched,
        python_split=python_split,
        stale_started_jobs=stale_started_jobs,
        flow_server_unmanaged=flow_server_unmanaged,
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
    if leftovers.jobs_paused_untracked:
        output.warning(
            f"Background jobs on {bench_name} are paused, and no fmx command is running on it.\n"
            "  Nothing is being processed: emails, scheduled jobs, backups.\n"
            f"  Resume them: fmx jobs resume {bench_name}"
        )
    if leftovers.maintenance_on:
        site = _primary_site(bench) or bench_name
        reload_cmd = _web_reload_command(bench)
        output.warning(
            f"Maintenance mode is on for {bench_name}, and no fmx command set it in this run.\n"
            "  Visitors see the maintenance page.\n"
            f"  Turn it off: fmx shell {bench_name} -c 'bench --site {site} set-config -g maintenance_mode 0 "
            f"&& {reload_cmd}'"
        )
    if leftovers.maintenance_abandoned:
        # Reached only when `check_and_warn`'s own repair below did not run or did not clear it
        # (e.g. the nginx reload failed) -- `check_leftovers` alone never repairs anything.
        output.warning(
            f"{bench_name}'s maintenance page is fmx's own, left up by an interrupted migration, "
            "and the bench is healthy again.\n"
            "  Visitors still see the maintenance page for no reason.\n"
            f"  Turn it off: fmx maintenance disable {bench_name}"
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
    if leftovers.python_split:
        web_version, workers_version = leftovers.python_split
        output.warning(
            f"{bench_name}'s processes run different Python versions (web {web_version}, workers {workers_version}).\n"
            f"  Apply one: fmx restart {bench_name}"
        )
    if leftovers.flow_server_unmanaged:
        # `migrate` when the bench has no `fm-flow` volume: a restart would render the program
        # and leave the daemon on the bind-mounted path, which crash-loops on macOS (B262).
        extra = (
            "" if leftovers.flow_server_unmanaged == "restart" else "\n  Its runtime volume is missing too."
        )
        output.warning(
            f"{bench_name} is set to run Frappe's AI agent daemon, and nothing is running it.\n"
            "  fmx claims it in common_site_config.json, so Frappe will not start its own,\n"
            f"  and no supervisor program for it is loaded.{extra}\n"
            f"  Start it: fmx {leftovers.flow_server_unmanaged} {bench_name}"
        )
    if leftovers.stale_started_jobs:
        n = leftovers.stale_started_jobs
        noun = "job" if n == 1 else "jobs"
        verb = "shows" if n == 1 else "show"
        pronoun = "it" if n == 1 else "them"
        output.warning(f"{n} interrupted {noun} on {bench_name} still {verb} as running; RQ marks {pronoun} failed within ~10 min.")


def check_and_warn(bench, output, *, lock_held_by_caller: bool = False) -> BenchLeftovers:
    """``check_leftovers`` + ``warn`` in one call -- what the command-layer hook uses.

    One leftover gets more than a warning: `maintenance_abandoned` is repaired HERE, right
    after `check_leftovers` found it, rather than just reported -- see `BenchLeftovers` and
    `_maintenance_abandoned` for why this is the one leftover of the five fmx can prove it
    owns. A failed repair leaves the flag set, so `warn` still names the manual command.
    """
    leftovers = check_leftovers(bench, lock_held_by_caller=lock_held_by_caller)
    if leftovers.maintenance_abandoned and clear_abandoned_maintenance_page(_bench_name(bench), output):
        leftovers.maintenance_abandoned = False
    warn(bench, output, leftovers)
    return leftovers
