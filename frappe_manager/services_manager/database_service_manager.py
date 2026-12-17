import json
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from frappe_manager import COMMON_SITE_CONFIG_FILE
from frappe_manager.docker import DOCKER_LINE_NOISE, ComposeFile, DockerClient, DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.logger import get_logger
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.services_manager.services_exceptions import (
    DatabaseServiceDBCreateFailed,
    DatabaseServiceDBExportFailed,
    DatabaseServiceDBImportFailed,
    DatabaseServiceDBNotFoundError,
    DatabaseServiceDBRemoveFailError,
    DatabaseServiceException,
    DatabaseServicePasswordNotFound,
    DatabaseServiceQueryAccessDenied,
    DatabaseServiceStartTimeout,
    dump_tool_reason,
    DatabaseServiceUserRemoveFailError,
)
from frappe_manager.site_manager.exceptions import BenchException
from frappe_manager.site_manager.modules.compose_shape import container_transit_path
from frappe_manager.utils.prune import format_size
from frappe_manager.utils.site import host_bench_dir

# The exact signatures a MariaDB/MySQL client prints when the TCP connection itself is refused,
# as opposed to a bad statement, a missing database or a permissions problem: the one shape worth
# retrying, because it is exactly the race a client hits in the window between "container running"
# and "server accepting connections" -- see wait_till_db_start's own docstring below, which can go
# green from a ping run INSIDE that same container before a SIBLING container's connection to it
# actually succeeds.
MARIADB_CONNECTION_REFUSED_MARKERS = ("error 2002", "error 2003", "(111)", "(113)", "(115)")

# wait_till_db_start's own probe -- is_db_running's `mariadb-admin ping` (and Postgres'
# `pg_isready`) run through `docker compose run`/`exec` -- had no bound of its own: a crash-
# looping container that never answers hung the call forever, which the OUTER attempt loop
# below could never recover from, because a hang is not a failure. This bounds the PROBE, not
# the engine's warm-up: a healthy-but-slow start is still covered by wait_till_db_start's own
# retry loop (`interval` * `timeout` attempts), so this only needs to cover one round trip --
# normally sub-second once the server answers, a few seconds when compose has to spin up a
# throwaway container for it. 15s leaves wide headroom over that cost while still catching a
# genuine hang within a small fraction of the outer loop's own budget, instead of the two
# compounding into something close to forever.
DB_PING_PROBE_TIMEOUT_SECONDS = 15

# `db_run_query`'s own callers -- create/drop a database, drop a user, list users or databases,
# the rollback ladder's information_schema verification -- are schema admin or a metadata SELECT,
# real work measured in milliseconds to a few seconds even against a large schema. This is NOT
# `db_export`/`db_import`/`db_export_all`'s bound: those move actual table data through
# `mariadb-dump`/`source` and can legitimately run for hours against a big database, so they stay
# unbounded and call `_compose_exec_or_run` directly rather than through `db_run_query`. 60s leaves
# generous headroom over a short query's real cost while still failing well within a human's
# patience instead of hanging forever behind a crash-looping container.
DB_SHORT_QUERY_TIMEOUT_SECONDS = 60

# The five statements mariadb-dump's own manual names as unsafe against a `--single-transaction`
# dump: "no other connection should use [ALTER|CREATE|DROP|RENAME TABLE, TRUNCATE TABLE]... use
# of them on a table to be dumped can cause the SELECT that is performed by mariadb-dump to
# retrieve the table contents to obtain incorrect contents OR FAIL." The failing half is already
# caught (a non-zero exit raises `DatabaseServiceDBExportFailed`); the silent half -- a clean exit
# over wrong data -- is what `_ddl_statement_counts`/`_ddl_activity_during` exist to make visible.
# `SHOW GLOBAL STATUS` counts these server-wide, not per-schema: a zero delta is a real guarantee
# nothing could have broken THIS dump's snapshot, a nonzero one names what ran without claiming
# which schema it touched -- a second bench's own migration tripping it while a different bench
# is dumped is the expected false-positive shape on fmx's one-engine-many-benches layout.
DDL_STATEMENT_COUNTERS = ("Com_alter_table", "Com_create_table", "Com_drop_table", "Com_rename_table", "Com_truncate")

# `wait_till_db_start`'s base interval*timeout budget (150s by default) is cold-start patience:
# InnoDB crash recovery / MARIADB_AUTO_UPGRADE on a large database can legitimately take minutes.
# Once that budget is spent with no sign of a crash loop, THIS is what earns more attempts:
# InnoDB's recovery runs in two phases, each with its own external progress line, and only ONE
# is active at a time -- see `_recovery_progress_marker` for which. The SCAN phase can itself be
# the slow part on a large redo backlog (measured live, test-host-2, throttled disk: "Read redo
# log up to LSN=45719" then "...LSN=16822755" then "...LSN=33599457", climbing roughly every
# 16s, for well over 150s before the scan even finished) and prints no page count at all while
# it runs -- a version of this bound that only watched the LATER "To recover: N pages" apply-
# phase line (quoted below) earned zero extension for the entire scan, reproducing the exact
# spurious timeout this exists to close. A climbing scan LSN is the same shape of evidence in
# the other direction: real, external proof of forward progress through a finite (if not yet
# fully known) backlog, inside the SAME container.
#
# The apply phase's own line -- "To recover: 51753 pages" (single batch) or "To recover: LSN
# 4088885278/4361842160; 106137 pages" (multi-batch), both quoted verbatim from a real SIGKILL +
# restart -- SHRINKS batch over batch (measured: 106137 then 17811 pages, 3.38s apart) once the
# scan finishes and this phase starts. Either direction of movement from the last reading is
# real, external proof of forward progress; the same reading, no reading, or a reading that
# moved the WRONG way is not, and earns no further patience.
#
# MARIADB_AUTO_UPGRADE does NOT scale with user data and needed no bound of its own here --
# measured on a cross-version restart with 10 populated user databases: `--upgrade-system-tables`
# touches only the ~26 fixed `mysql.*` tables, in ~30ms, and explicitly skips user tables ("Phase
# 6/8: ... Skipped"). An earlier version of this comment claimed otherwise; it was wrong.
#
# `docker logs` is also the ONLY externally-visible readiness channel before a connection
# succeeds: the image ships no Dockerfile HEALTHCHECK, and its own healthcheck.sh needs a live
# SQL connection, the same thing `is_db_running` is already polling for.
DB_RECOVERY_LOG_TAIL_LINES = 20

# Bounds the `docker logs` read itself, same shape as DB_PING_PROBE_TIMEOUT_SECONDS above: a
# wedged daemon must not turn "is it still recovering" into a second hang stacked on the wait
# it is trying to extend.
DB_RECOVERY_LOG_EXEC_TIMEOUT_SECONDS = 15

# Independent backstop on the TOTAL extension granted past the base budget. Each extra attempt
# below requires FRESH evidence -- the scan LSN strictly bigger, or the page count strictly
# smaller, than the last read -- so a genuinely recovering engine is bounded by its own real,
# finite backlog, never by this number. This only guards the pathological case the size-based
# formula it replaced could not rule out either: a parsing bug (or a compromised container)
# feeding an endless manufactured sequence of "progress". An hour covers every real recovery
# measured many times over.
DB_RECOVERY_EXTENSION_CAP_SECONDS = 3600

# The scan phase's own progress line, printed repeatedly (roughly every 16s, measured) and
# independently of the "Starting crash recovery from checkpoint" line -- a poll never needs that
# anchor, just the last climbing LSN. Only active BEFORE the apply phase's "To recover" line
# starts appearing; the two never progress at once, so `_recovery_progress_marker` below reads
# whichever is the LAST match of either kind.
_RECOVERY_SCAN_LSN_RE = re.compile(r"Read redo log up to LSN=(\d+)")

# The apply phase's own progress line -- see this file's top-of-section comment for real quoted
# examples; `.*?` skips the optional "LSN A/B; " prefix without needing to parse it.
_RECOVERY_PAGES_REMAINING_RE = re.compile(r"To recover:.*?(\d+) pages")


def _recovery_progress_marker(docker_client: DockerClient, service: str) -> tuple[str, int] | None:
    """The LAST recovery-progress line in `service`'s recent log, read chronologically: either
    `("scan", X)` from the redo-log scan phase (X GROWS toward an end-of-log LSN not yet known
    to the caller) or `("pages", N)` from the later apply phase (N SHRINKS toward zero). None
    when neither line is present -- not mid-recovery, or the log itself could not be read -- and
    a caller must treat "can't tell" exactly like "no progress visible", never guess a value.
    """
    try:
        output = docker_client.compose.logs(
            services=[service],
            tail=DB_RECOVERY_LOG_TAIL_LINES,
            stream=False,
            exec_timeout=DB_RECOVERY_LOG_EXEC_TIMEOUT_SECONDS,
        )
        marker: tuple[str, int] | None = None
        for line in output.stdout:
            pages_match = _RECOVERY_PAGES_REMAINING_RE.search(line)
            if pages_match:
                marker = ("pages", int(pages_match.group(1)))
                continue
            scan_match = _RECOVERY_SCAN_LSN_RE.search(line)
            if scan_match:
                marker = ("scan", int(scan_match.group(1)))
    except Exception:
        return None
    else:
        return marker


def _service_restart_count(docker_client: DockerClient, compose_file_manager: ComposeFile, service: str) -> int | None:
    """RestartCount of `service`'s own container -- not the throwaway one `_compose_exec_or_run`
    spins up to probe it -- straight from `docker inspect`, which asks the daemon about the
    container's own recorded state rather than running anything INSIDE it, so this cannot hang
    on the same crash-looping container `is_db_running` is busy failing to reach.

    None means "no signal", on purpose, for two cases a caller must not treat as 0: the
    container does not exist yet (nothing to inspect), and `docker inspect` itself failing
    (`container_inspect` already degrades that to `{}`). Either read as 0 would make "never
    created" indistinguishable from "created and never restarted", and a caller comparing two
    None-as-zero reads could see a false climb between "doesn't exist" and "exists, 0 restarts".
    """
    container_name = compose_file_manager.get_container_names().get(service)
    if container_name is None:
        return None
    count = docker_client.container_inspect(container_name, format="{{json .RestartCount}}")
    return count if isinstance(count, int) else None


def retry_on_connection_refused(
    fn: Callable[[], Any],
    *,
    markers: tuple[str, ...],
    service_name: str,
    total_timeout: int = 30,
    interval: int = 2,
) -> Any:
    """Retry `fn` -- the client's OWN real query -- while it fails with one of `markers`, bounded
    by `total_timeout`. This is what makes "ready" mean "the next query gets through" instead of
    "a same-container ping came back clean": any other failure (bad SQL, access denied, disk full)
    raises on the first attempt, unretried. Exhausting the timeout raises the same exception
    `wait_till_db_start` does, because it is the same condition: the server never became
    reachable, just discovered by a real query instead of a probe.
    """
    deadline = time.monotonic() + total_timeout
    while True:
        try:
            return fn()
        except DockerException as e:
            text = " ".join(e.output.combined).lower()
            if not any(marker in text for marker in markers):
                raise
            if time.monotonic() >= deadline:
                raise DatabaseServiceStartTimeout(total_timeout, service_name) from e
            time.sleep(interval)


# `db_export`/`db_export_all` refresh the head this often while mysqldump/pg_dump run: fast
# enough that a human watching an interactive terminal sees real motion, cheap enough that an
# extra `stat()` every couple of seconds is noise next to a dump that can run for hours.
EXPORT_PROGRESS_POLL_SECONDS = 2.0

# `db_import`'s own heartbeat (see `_elapsed_head`) carries no growing number, only elapsed
# time, so every tick is a NEW line in a non-interactive/CI log (nothing to deduplicate against,
# unlike a byte count that often repeats between polls). `_RECOVERY_SCAN_LSN_RE`'s own comment,
# two files over (migrate_1_0_0.py), already established "roughly every 16s" as the accepted
# cadence for a legitimately long engine operation with no finer-grained evidence to show; this
# reuses that same figure rather than inventing a different one.
IMPORT_PROGRESS_POLL_SECONDS = 15.0


def _ensure_writable_dir(path: Path) -> None:
    """Make `path` a directory a dump can be written into, including when it is a DANGLING SYMLINK.

    `mkdir(exist_ok=True)` raises FileExistsError on one of those: the link exists, so the path is
    taken, but it is not a directory, so `exist_ok` does not apply. Measured on a real bench whose
    `workspace/frappe-bench/logs` points through two symlinks at a directory that was not restored
    -- all four benches failed with "[Errno 17] File exists" where a plainly absent path worked.
    The link's TARGET is what gets created, because replacing the link would silently detach a path
    the deployer owns and point fmx's dump somewhere the bench does not read.
    """
    if path.is_symlink() and not path.exists():
        target = Path(os.readlink(path))
        if not target.is_absolute():
            target = path.parent / target
        target.mkdir(parents=True, exist_ok=True)
        return
    path.mkdir(parents=True, exist_ok=True)


def _host_transit_path(compose_file_manager: ComposeFile, container_path: Path) -> Path | None:
    """The host twin of a container path built by `container_transit_path` -- the one directory
    a container can hand a file to the host through in EITHER runtime (see that function's own
    docstring). Every current `db_export`/`db_export_all` caller builds its `export_file_path`
    that way, so the dump is visible, growing, on the host WHILE it is written, in mount runtime
    and image runtime alike -- `None` only for a path that was not built through it, in which
    case there is nothing to poll, not an error worth raising over a progress line.
    """
    try:
        rel = container_path.relative_to("/workspace")
    except ValueError:
        return None
    return compose_file_manager.compose_path.parent / "workspace" / rel


def _file_size_head(label: str, host_path: Path | None) -> Callable[[], str | None]:
    """`_ProgressHead`'s `make_text` for a destination that grows while it is written: the
    cheap, honest signal `db_export`/`db_export_all` prefer. `None` (skip this tick) before the
    dump tool has even created the file yet, or when `host_path` itself could not be resolved.
    """
    if host_path is None:
        return lambda: None

    def make_text() -> str | None:
        try:
            size = host_path.stat().st_size
        except OSError:
            return None
        return f"{label} ({format_size(size)} written)"

    return make_text


def _elapsed_head(label: str) -> Callable[[], str]:
    """`_ProgressHead`'s `make_text` for `db_import`/restore, which has no growing destination
    to poll: the write lands inside the engine's own storage -- a named volume, an external
    managed server, or a bind mount this manager has no portable way to even locate, let alone
    stat() safely. The client itself prints nothing per statement in batch mode either (checked:
    neither `mariadb -e "source ..."` nor `psql -f` echoes anything without an explicit verbose
    flag); turning one on would echo every statement in the dump instead -- thousands of lines
    for an ordinary bench, which is noise, not progress. An elapsed-time heartbeat is the one
    honest thing left to show: proof the process is still alive, not proof of how far it has got.
    """
    started = time.monotonic()

    def make_text() -> str:
        return f"{label} ({int(time.monotonic() - started)}s elapsed)"

    return make_text


class _ProgressHead:
    """Keeps the output head alive with fresh text while a `_compose_exec_or_run(stream=False)`
    call blocks the calling thread for a long time -- a daemon thread polls `make_text` every
    `interval` seconds and pushes whatever it returns onto `output.change_head`; `None` skips
    that tick rather than clobbering the head with a transient gap. Only a side-watcher, never
    the thing that runs the dump itself: the subprocess call stays on the calling thread, in the
    `with` body, exactly as unbounded as before.
    """

    def __init__(self, output: OutputHandler, make_text: Callable[[], str | None], interval: float) -> None:
        self._output = output
        self._make_text = make_text
        self._interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "_ProgressHead":
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            text = self._make_text()
            if text is not None:
                self._output.change_head(text)


class DatabaseServerServiceInfo(BaseModel):
    host: str
    user: str
    port: int
    password: str
    name: str | None = None
    # True when the endpoint is a database fm does not own. `host` is then a DNS name rather
    # than a compose service, so there is no container to exec the client into.
    external: bool = False

    @classmethod
    def import_from_compose_file(
        cls,
        compose_service_name: str,
        compose_file_manager: ComposeFile,
        raise_exception: bool = True,
    ):
        """
        Provides info about a database server
        """
        compose_service_envs = compose_file_manager.get_envs(container=compose_service_name)

        info: dict[str, Any] = {}
        info["user"] = "root"
        info["host"] = compose_service_name
        info["port"] = 3306

        if "MYSQL_ROOT_PASSWORD_FILE" in compose_service_envs:
            password_path: Path = compose_file_manager.get_secret_file_path("db_root_password")
            info["password"] = password_path.read_text()
        elif "MYSQL_ROOT_PASSWORD" in compose_service_envs:
            info["password"] = compose_service_envs["MYSQL_ROOT_PASSWORD"]
        elif raise_exception:
            raise DatabaseServicePasswordNotFound(compose_service_name)

        return cls(**info)

    @classmethod
    def import_from_bench(cls, site_name: str, bench_path: Path, raise_exception=False, external: bool = False):
        """
        Provides info about a database server

        The site file wins over the common one. fm no longer writes `db_host` and `db_port` into
        `common_site_config.json` because the endpoint belongs to a site, so common is read only
        as a fallback for benches created before that cutover.
        """

        # Keyed by SITE: `sites/<site>/site_config.json` is where the endpoint lives. The
        # parameter was called `bench_name`, which is the same string only while a bench holds one
        # site named after it.
        site_config_file: Path = host_bench_dir(bench_path) / "sites" / site_name / "site_config.json"
        common_site_config_file: Path = host_bench_dir(bench_path) / "sites" / COMMON_SITE_CONFIG_FILE

        info: dict[str, Any] = {"external": external}

        info["password"] = None

        if common_site_config_file.exists():
            with open(common_site_config_file) as f:
                common_site_config = json.load(f)
                if common_site_config:
                    info["host"] = common_site_config.get("db_host")
                    info["port"] = common_site_config.get("db_port")

        if site_config_file.exists():
            with open(site_config_file) as f:
                site_config = json.load(f)
                if site_config:
                    info["host"] = site_config.get("db_host") or info.get("host")
                    info["port"] = site_config.get("db_port") or info.get("port")
                    info["name"] = site_config["db_name"]
                    # v16 has a real `db_user` key, so the login user no longer has to equal the
                    # schema name. v15 has no such key and falls back to the name, as before.
                    info["user"] = site_config.get("db_user") or site_config["db_name"]
                    info["password"] = site_config["db_password"]

        if not info.get("port"):
            info["port"] = 3306
        # A site with no usable `site_config.json` has no endpoint, user or password to report, and
        # `cls(**info)` would fail it as three separate missing pydantic fields -- a validation dump
        # naming the model instead of the site. Said here instead, because the caller can act on it.
        # Not governed by `raise_exception`, which covers only the password below: an unreadable
        # site is unusable to every caller either way.
        if not site_config_file.exists():
            raise BenchException(
                site_name,
                f"{site_config_file} does not exist, so {site_name} has no database to act on. The "
                f"site is recorded in bench_config.toml but absent on disk, which is what an "
                f"interrupted removal leaves behind; finish it with 'fmx delete <bench>/{site_name}'.",
            )

        if "user" not in info:
            raise BenchException(
                site_name,
                f"{site_config_file.name} records no db_name, so {site_name} has no database to act on.",
            )

        if raise_exception and not info["password"]:
            raise BenchException(
                site_name,
                f"Password for the db user doesn't exits in either {common_site_config_file.name},{site_config_file.name}",
            )

        return cls(**info)


class DatabaseServiceManager(Protocol):
    database_server_info: DatabaseServerServiceInfo
    compose_file_manager: ComposeFile
    docker_client: DockerClient

    def __init__(
        self,
        database_server_info: DatabaseServerServiceInfo,
        compose_file_manager: ComposeFile,
        docker_client: DockerClient,
    ) -> None: ...

    def remove_user(self, db_user: str, db_user_host: str = "%", remove_all_host: bool = False): ...

    def check_user_exists(self, db_user: str): ...

    def check_db_exists(self, db_name: str): ...

    def remove_db(self, db_name: str): ...

    def wait_till_db_start(self, interval: int = 5, timeout: int = 30) -> bool: ...

    def db_import(self, db_name: str, host_db_file_path: Path, force: bool = False): ...


class MariaDBManager(DatabaseServiceManager):
    def __init__(
        self,
        database_server_info: DatabaseServerServiceInfo,
        compose_file_manager: ComposeFile,
        docker_client: DockerClient,
        run_on_compose_service: str | None = None,
        output_handler: OutputHandler | None = None,
        mysql_home: str | None = None,
    ) -> None:
        """
        Database manager
        """
        self.database_server_info: DatabaseServerServiceInfo = database_server_info
        self.compose_file_manager: ComposeFile = compose_file_manager
        self.docker_client: DockerClient = docker_client
        self.output = output_handler or get_global_output_handler()
        self.logger = get_logger(component="database")

        self.run_on_compose_service: str

        if run_on_compose_service:
            self.run_on_compose_service = run_on_compose_service
        elif self.database_server_info.external:
            # An external endpoint has no container to exec into: `host` is a DNS name, not a
            # compose service. The bench's frappe service ships the mariadb client, so the
            # client runs there and dials the endpoint over the network.
            self.run_on_compose_service = "frappe"
        else:
            self.run_on_compose_service = self.database_server_info.host

        # Credentials and endpoint are emitted together, from one object, so a password can
        # only ever travel to the host it was minted for. `import_from_compose_file` is the
        # only source of the mariadb root password and it hardcodes `host` to the compose
        # service name, which is why that password cannot reach an external server.
        self.client_flags = (
            f"-u'{self.database_server_info.user}' -p'{self.database_server_info.password}' "
            f"-P{self.database_server_info.port} -h'{self.database_server_info.host}'"
        )

        # Canonical client names only. MariaDB 11.x images no longer ship the legacy
        # mysql/mysqladmin/mysqldump symlinks (verified absent in mariadb:11.8), while
        # mariadb, mariadb-admin and mariadb-dump exist in both the engine image and
        # the bench image.
        self.base_command = f"/usr/bin/mariadb {self.client_flags} "
        self.base_query = "-e "

        # Every CLI shell-out is plaintext unless the client reads an option file, and
        # MYSQL_HOME=<dir> is what makes it read <dir>/my.cnf. None means mariadb, where
        # there is no TLS to carry, so no env is emitted at all.
        self._env: list[str] | None = [f"MYSQL_HOME={mysql_home}"] if mysql_home else None

    def _is_service_running(self, service: str) -> bool:
        """Check if a service is running."""
        all_statuses = self.docker_client.compose.get_all_services_status()
        containers = self.compose_file_manager.get_container_names()
        service_container = containers.get(service)

        for status in all_statuses:
            if status.get("Name") == service_container:
                return status.get("State") == "running"
        return False

    def _compose_exec_or_run(
        self,
        command: str,
        stream: bool = False,
        user: str | None = None,
        rm: bool = False,
        entrypoint: str | None = None,
        expected_failure: bool = False,
        exec_timeout: float | None = None,
    ):
        # `exec` targets a container docker already reports as running; `run` spins up a
        # throwaway one when it isn't. Either way the subprocess call is unbounded unless
        # `exec_timeout` says otherwise -- a probe racing a possibly-wedged container passes
        # one; a query, export or import (which can legitimately run long) does not.
        if self._is_service_running(self.run_on_compose_service):
            return self.docker_client.compose.exec(
                self.run_on_compose_service,
                command=command,
                stream=stream,
                env=self._env,
                expected_failure=expected_failure,
                exec_timeout=exec_timeout,
            )
        if self.run_on_compose_service == "frappe":
            # The external-DB case runs the client from the bench's own frappe container
            # (there is no mariadb container to exec into). A raw `--entrypoint <command>`
            # skips /entrypoint.sh's gosu/setpriv uid remap outright, so `--user frappe`
            # resolved by NAME to the image's baked uid 1000, not the host's. Routing through
            # the image's lightweight /exec-entrypoint.sh instead keeps the remap and drops
            # the name-based user override, same as every other one-shot run against this
            # service (bench_app.py, bench_orchestrator.py, bench_docker.py) -- the bounded,
            # named probe shape just below still applies: a killed CLI orphans this container
            # exactly the same way it would any other one-shot run.
            run_name = f"fm-db-probe-{uuid.uuid4().hex[:8]}" if exec_timeout is not None else None
            return self.docker_client.compose.run(
                self.run_on_compose_service,
                stream=stream,
                rm=rm,
                name=run_name,
                entrypoint="/exec-entrypoint.sh",
                command=command,
                env=self._env,
                expected_failure=expected_failure,
                exec_timeout=exec_timeout,
            )
        # `compose.run` with an `exec_timeout` needs a name: SIGKILLing the CLI on timeout
        # leaves the container it started running and un-removed (compose's own --rm is
        # client-side cleanup, which a killed CLI never gets to perform), so the ONLY way back
        # to zero containers is `docker rm -f` by name. Unbounded calls (export/import) need
        # no name: they are expected to outlive the CLI only by seconds, if ever.
        run_name = f"fm-db-probe-{uuid.uuid4().hex[:8]}" if exec_timeout is not None else None
        return self.docker_client.compose.run(
            self.run_on_compose_service,
            stream=stream,
            user=user,
            rm=rm,
            name=run_name,
            entrypoint=command,
            env=self._env,
            expected_failure=expected_failure,
            exec_timeout=exec_timeout,
        )

    def db_run_query(
        self,
        query: str,
        on_failure: Callable[[], DatabaseServiceException] | None = None,
        capture_output: bool = False,
        exec_timeout: float | None = DB_SHORT_QUERY_TIMEOUT_SECONDS,
    ):
        base_command = self.base_command

        if capture_output:
            base_command += "--batch --skip-column-names "

        db_query = base_command + self.base_query + query

        try:
            output = retry_on_connection_refused(
                lambda: self._compose_exec_or_run(
                    db_query,
                    stream=not capture_output,
                    rm=True,
                    exec_timeout=exec_timeout,
                ),
                markers=MARIADB_CONNECTION_REFUSED_MARKERS,
                service_name=self.run_on_compose_service,
            )
            if capture_output:
                return output
            self.output.live_lines(output, line_filters=DOCKER_LINE_NOISE)
        except DockerException as e:
            if on_failure is not None:
                raise on_failure() from e
            raise

    def wait_till_db_start(self, interval: int = 5, timeout: int = 30) -> bool:
        # `interval` * `timeout` (default 150s of sleeping, plus up to `timeout` *
        # DB_PING_PROBE_TIMEOUT_SECONDS if every probe itself hangs its full 15s) is patience
        # for a COLD START: InnoDB crash recovery / MARIADB_AUTO_UPGRADE on a large database can
        # legitimately take minutes, inside the SAME container, which never restarts while it
        # works -- so this budget is left exactly as it was, for every caller alike, rather than
        # shortened. A dead engine is a different shape entirely: a datadir the server cannot
        # even open makes it exit immediately, and `restart: always` (every global-db/postgres
        # container fm writes carries it unconditionally) recreates it, over and over, which a
        # climbing RestartCount can see directly -- no need to guess a shorter number and risk
        # cutting off exactly the slow-but-healthy start this budget exists for.
        #
        # Exhausting `timeout` attempts with RestartCount still flat is not "give up" either: it
        # is the SAME evidence that rules out a dead engine, so every attempt past that point
        # reads `docker logs` for InnoDB's own recovery-progress marker (see
        # `_recovery_progress_marker`'s own comment for the two shapes it reads) and earns ONE
        # more attempt whenever that marker moved in the progress direction since the last read
        # -- real, external proof the engine is still working through a finite backlog, not a
        # second guessed number. No progress (same reading, no reading, or a reading of a
        # DIFFERENT kind than last time, which is itself a phase transition and so progress by
        # definition) still earns nothing when the kind is unchanged and the value did not move
        # the right way: a crash loop is still checked every attempt below, extended or not, and
        # DB_RECOVERY_EXTENSION_CAP_SECONDS backstops the extension itself against a run of
        # fabricated progress.
        last_restart_count = _service_restart_count(self.docker_client, self.compose_file_manager, self.run_on_compose_service)
        last_marker: tuple[str, int] | None = None
        attempts = timeout
        i = 0
        while i < attempts:
            if self.is_db_running():
                return True
            restart_count = _service_restart_count(self.docker_client, self.compose_file_manager, self.run_on_compose_service)
            # A read of 0 proves nothing by itself -- `compose up --force-recreate` always starts
            # a fresh container at 0 -- so only an INCREASE since the last poll counts: that can
            # only mean the container exited and got recreated by its own restart policy since we
            # last looked, which a healthy recovery still running inside its original container
            # never produces, however long it takes.
            if last_restart_count is not None and restart_count is not None and restart_count > last_restart_count:
                raise DatabaseServiceStartTimeout(
                    interval * (i + 1),
                    self.run_on_compose_service,
                    message="DB container is crash-looping (restarted while waiting for it); gave up after {}s rather than exhausting the full wait.",
                )
            if restart_count is not None:
                last_restart_count = restart_count
            i += 1
            if i >= timeout and (attempts - timeout) * interval < DB_RECOVERY_EXTENSION_CAP_SECONDS:
                marker = _recovery_progress_marker(self.docker_client, self.run_on_compose_service)
                progressed = False
                if marker is not None:
                    kind, value = marker
                    if last_marker is None or last_marker[0] != kind:
                        progressed = True
                    elif kind == "pages":
                        progressed = value < last_marker[1]
                    else:
                        progressed = value > last_marker[1]
                if progressed:
                    attempts += 1
                if marker is not None:
                    last_marker = marker
            time.sleep(interval)
        total_timeout = interval * attempts
        raise DatabaseServiceStartTimeout(total_timeout, self.run_on_compose_service)

    def is_db_running(self) -> bool:
        db_started_command = f"mariadb-admin {self.client_flags} ping"
        try:
            # A non-zero exit here just means the server is not up yet; wait_till_db_start
            # keeps polling, so this is not a real failure.
            output = self._compose_exec_or_run(
                db_started_command,
                stream=False,
                rm=True,
                entrypoint=None,
                expected_failure=True,
                exec_timeout=DB_PING_PROBE_TIMEOUT_SECONDS,
            )
            return "mysqld is alive" in " ".join(output.stdout)
        except DockerException as e:
            # Callers then wait up to 150s and blame a startup timeout. Access-denied and
            # connection-refused are different problems, and this is the only place that knows.
            self.logger.debug(f"db ping failed on {self.run_on_compose_service}: {e}")
            return False

    def _ddl_statement_counts(self) -> dict[str, int] | None:
        """`SHOW GLOBAL STATUS` for `DDL_STATEMENT_COUNTERS`, as a snapshot to diff across a dump.

        None means the query itself could not be answered (a stricter external server, a
        mid-dump connection hiccup) -- never coerced to zero, the same distinction
        `_engine_state_snapshot` draws for a NULL `table_rows`: "could not check" and "checked,
        nothing moved" are different facts, and a caller folding the first into the second would
        report a guarantee this never established.

        Goes straight through `_compose_exec_or_run`, not `db_run_query`: a connection refused
        here must fail soft, once, not retry -- `db_export`'s own `retry_on_connection_refused`
        already covers the dump itself, and retrying evidence-gathering too would only delay it
        for no gain, since a server still refusing by the time evidence gives up would refuse the
        dump's own retry identically.
        """
        names = ",".join(f'"{name}"' for name in DDL_STATEMENT_COUNTERS)
        query = (
            "'SELECT variable_name, variable_value FROM information_schema.global_status "
            f"WHERE variable_name IN ({names});'"
        )
        command = f"{self.base_command}--batch --skip-column-names {self.base_query}{query}"
        try:
            output = self._compose_exec_or_run(
                command,
                stream=False,
                rm=True,
                exec_timeout=DB_SHORT_QUERY_TIMEOUT_SECONDS,
            )
        except DockerException as e:
            self.logger.debug(f"could not read DDL-statement counters: {e}")
            return None
        counts = dict.fromkeys(DDL_STATEMENT_COUNTERS, 0)
        for line in output.stdout:
            name, value = line.split("\t")
            counts[name] = int(value)
        return counts

    def _ddl_activity_during(self, before: dict[str, int] | None, db_name: str) -> dict[str, int] | None:
        """Diffs `before` against a fresh snapshot taken right after the dump returns, and warns
        once if anything moved. None -- not `{}` -- whenever either snapshot was unavailable, so
        a caller cannot read "could not check" as "checked clean". See `DDL_STATEMENT_COUNTERS`
        for what moving means and why a nonzero delta here does not by itself convict this dump.
        """
        if before is None:
            return None
        after = self._ddl_statement_counts()
        if after is None:
            return None
        moved = {name: after[name] - before[name] for name in before if after[name] != before[name]}
        if moved:
            self.logger.warning(
                f"{db_name}: {', '.join(f'{k}={v}' for k, v in moved.items())} ran on this server "
                "while its --single-transaction dump was in flight. mariadb-dump's own manual: this "
                "can make the dump's contents wrong with no error at all -- the exit code already "
                "checked cannot see that, only this counter diff can."
            )
        return moved

    def get_db_users(self) -> dict[str, str]:
        show_db_user_command = "'SELECT User, Host FROM mysql.user;'"
        output: SubprocessOutput = self.db_run_query(
            show_db_user_command,
            on_failure=lambda: DatabaseServiceException(
                self.database_server_info.host, "Failed to determine mysql users."
            ),
            capture_output=True,
        )
        user_list: dict[str, str] = {}
        for line in output.stdout:
            username, host = line.split("\t")
            user_list[username] = host
        return user_list

    def check_user_exists(self, username: str, host: str | None = None) -> bool:
        user_list = self.get_db_users()
        if username not in user_list:
            return False
        if not host:
            return True
        if not user_list[username] == host:
            return False
        return True

    def get_all_databases(self) -> list[str]:
        db_exits_commmand = "'SHOW DATABASES;'"
        db_exits_exception = DatabaseServiceException(
            self.database_server_info.host,
            "Failed to get list of all databases.",
        )
        try:
            output: SubprocessOutput = self.db_run_query(db_exits_commmand, capture_output=True)
            return output.stdout
        except DockerException as e:
            combined = " ".join(e.output.combined).lower()
            if "access denied" in combined:
                raise DatabaseServiceQueryAccessDenied(db_exits_commmand)
            # A stopped engine is not a failed query: the same DockerException arrives either way,
            # and reporting the query made "Failed to get list of all databases" the only thing an
            # operator saw while the honest sentence sat in fm.log (measured on a 0.19.0 upgrade).
            if not self._is_service_running(self.run_on_compose_service):
                raise DatabaseServiceException(
                    self.database_server_info.host,
                    f"{self.run_on_compose_service} is not running, so its databases cannot be listed. "
                    "Start it with 'fmx services start', then run this again.",
                ) from e
        raise db_exits_exception

    def check_db_exists(self, db_name: str):
        databases = self.get_all_databases()
        return db_name in databases

    def remove_user(self, db_user: str, db_user_host: str = "%", remove_all_host: bool = False):
        users = {db_user: db_user_host}

        if remove_all_host:
            users = self.get_db_users()

        for user, host in users.items():
            if db_user == user:
                self.db_run_query(
                    f"'DROP USER `{user}`@`{host}`;'",
                    on_failure=lambda u=user, h=host: DatabaseServiceUserRemoveFailError(u, h),
                )

    def remove_db(self, db_name: str):
        remove_db_command = f"'DROP DATABASE `{db_name}`;'"

        self.db_run_query(
            remove_db_command,
            on_failure=lambda: DatabaseServiceDBRemoveFailError(db_name, self.database_server_info.host),
        )

    def db_export(self, db_name: str, export_file_path: str | Path) -> dict[str, int] | None:
        if not self.check_db_exists(db_name):
            raise DatabaseServiceDBNotFoundError(db_name, self.run_on_compose_service)

        if isinstance(export_file_path, Path):
            export_file_path = str(export_file_path.absolute())

        # `--single-transaction` is the same fix `db_export_all` already carries two methods
        # down, applied here: without it mariadb-dump falls back to `--lock-tables`, which
        # blocks every writer against THIS schema for the whole dump instead of taking a
        # point-in-time snapshot -- and refuses outright on a managed external server where
        # `LOCK TABLES` is denied, since `--single-transaction` needs no table lock at all
        # (SELECT/TRIGGER is enough). The snapshot it buys is consistent for InnoDB only -- a
        # MyISAM or Aria table is still read live mid-dump -- but every table Frappe itself
        # creates is InnoDB, so this covers every site this reaches in practice. `--routines
        # --events` carry a site's own stored procedures/functions/events the same way
        # `db_export_all` already carries the server's; `--triggers` is mariadb-dump's own
        # default and kept explicit for the same reason `db_export_all` does.
        #
        # `--master-data`/`--source-data` (the binlog position mariadb-dump can stamp onto a
        # dump) was considered and rejected, not omitted by oversight: it needs the binary log
        # enabled, and fmx's own mariadb conf tree is copied verbatim from the stock image
        # (`services.py`'s `host_run_cp` of `/etc/mysql`) with logging off. Adding the flag would
        # not produce a position here; it would make every dump against fmx's own engine refuse
        # outright. What it does NOT cover either way: see `DDL_STATEMENT_COUNTERS`.
        db_export_command = (
            f"mariadb-dump {self.client_flags} {db_name} "
            "--single-transaction --quick --routines --events --triggers "
            f"--result-file={export_file_path}"
        )

        before = self._ddl_statement_counts()
        host_path = _host_transit_path(self.compose_file_manager, Path(export_file_path))
        # A missing destination is fmx's to create, not a database failure to report: mariadb-dump
        # answers one with "Can't create/write to file ... (Errcode: 2)", which surfaced as "DB
        # export failed for db name <site>" and sent an operator hunting grants (measured, 0.19.0).
        if host_path is not None:
            _ensure_writable_dir(host_path.parent)
        try:
            with _ProgressHead(self.output, _file_size_head(f"Backing up {db_name}", host_path), EXPORT_PROGRESS_POLL_SECONDS):
                output = retry_on_connection_refused(
                    lambda: self._compose_exec_or_run(
                        db_export_command,
                        stream=False,
                        rm=True,
                        entrypoint=db_export_command,
                    ),
                    markers=MARIADB_CONNECTION_REFUSED_MARKERS,
                    service_name=self.run_on_compose_service,
                )
        except DockerException as e:
            # mariadb-dump's own stderr -- disk full, access denied, unknown database -- is the
            # answer to "why did my dump fail?", and it was dropped on the floor here.
            self.logger.debug(f"db export failed for {db_name}: {e}")
            raise DatabaseServiceDBExportFailed(self.run_on_compose_service, db_name, dump_tool_reason(e)) from e
        return self._ddl_activity_during(before, db_name)

    def db_export_all(self, export_file_path: str | Path) -> dict[str, int] | None:
        """Dump every database, including the mysql schema, into one file.

        db_export covers a single schema, which is the right unit for a bench. An
        engine-level operation needs the whole server: without the grant tables a
        restore would come back with no users, so the sites could not connect.

        This is the rollback ladder's last rung for an engine upgrade -- the fallback once the
        datadir/volume copy exists to fall back to. That copy now runs under its own
        `FLUSH TABLES WITH READ LOCK`, held for the whole copy; this dump runs AFTER that lock is
        released, not inside it, so a concurrent DDL statement (see `DDL_STATEMENT_COUNTERS`) is
        possible here in a way it is not for the copy. Moving this dump inside that same lock
        window would close the gap, but at the cost of extending an already-total write outage by
        however long the logical dump itself takes -- typically much longer than the physical
        copy it would ride alongside -- to close a race already narrowed by the drain the
        migration runs first. That tradeoff belongs to the caller that holds the lock, not here;
        unlike the binlog position, it is an avoidance, not evidence this function could capture
        on its own.
        """
        if isinstance(export_file_path, Path):
            export_file_path = str(export_file_path.absolute())

        db_export_command = (
            f"mariadb-dump {self.client_flags} "
            "--all-databases --single-transaction --quick --routines --events --triggers "
            # MariaDB loads grant tables into memory only at startup or on an explicit
            # FLUSH PRIVILEGES -- `source`ing this dump into a fresh server otherwise restores
            # every user row to disk while the running server keeps serving the fresh-init
            # privilege set, so every site's auth fails until something flushes. This flag makes
            # mariadb-dump append that FLUSH PRIVILEGES statement to the file itself, so it fires
            # inside whatever session loads the dump -- fmx's restore rung or an operator's hand
            # restore from RESTORE.txt alike.
            "--flush-privileges "
            f"--result-file={export_file_path}"
        )

        before = self._ddl_statement_counts()
        host_path = _host_transit_path(self.compose_file_manager, Path(export_file_path))
        try:
            with _ProgressHead(self.output, _file_size_head("Backing up all databases", host_path), EXPORT_PROGRESS_POLL_SECONDS):
                retry_on_connection_refused(
                    lambda: self._compose_exec_or_run(
                        db_export_command,
                        stream=False,
                        rm=True,
                        entrypoint=db_export_command,
                    ),
                    markers=MARIADB_CONNECTION_REFUSED_MARKERS,
                    service_name=self.run_on_compose_service,
                )
        except DockerException as e:
            self.logger.debug(f"db export (all databases) failed: {e}")
            raise DatabaseServiceDBExportFailed(self.run_on_compose_service, "--all-databases", dump_tool_reason(e)) from e
        return self._ddl_activity_during(before, "--all-databases")

    def db_create(self, db_name):
        create_db_command = f"'CREATE DATABASE IF NOT EXISTS `{db_name}`';"
        self.db_run_query(
            create_db_command,
            on_failure=lambda: DatabaseServiceDBCreateFailed(self.run_on_compose_service, db_name),
        )

    def db_import(self, db_name: str, host_db_file_path: Path, force: bool = False):
        if not self.check_db_exists(db_name):
            if force:
                self.db_create(db_name)
            else:
                raise DatabaseServiceDBNotFoundError(db_name, self.run_on_compose_service)

        source = str(host_db_file_path.absolute())

        # `compose cp` writes into whatever container exists right now, but a STOPPED
        # service is imported through `compose run` -- a brand-new container that never
        # saw that copy, so `source /tmp/...` fails with "Failed to open file". Staging
        # through the transit dir instead (the one path every runtime mode bind-mounts,
        # same as db_export) means the host write lands wherever the container actually
        # runs. Keyed by a uuid, not the dump's own name: two imports running at once
        # must not race through the same staged path.
        transit_name = f"import-{uuid.uuid4().hex}-{host_db_file_path.name}"
        container_db_file_path, transit_rel = container_transit_path(transit_name)
        bench_path = self.compose_file_manager.compose_path.parent
        host_staged_path = bench_path / "workspace" / transit_rel
        host_staged_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, host_staged_path)

        db_import_command = self.base_command + f" {db_name} -e 'source {container_db_file_path}'"

        label = f"Restoring {format_size(host_db_file_path.stat().st_size)} into {db_name}"
        try:
            with _ProgressHead(self.output, _elapsed_head(label), IMPORT_PROGRESS_POLL_SECONDS):
                retry_on_connection_refused(
                    lambda: self._compose_exec_or_run(
                        db_import_command,
                        stream=False,
                        rm=True,
                        entrypoint=None,
                    ),
                    markers=MARIADB_CONNECTION_REFUSED_MARKERS,
                    service_name=self.run_on_compose_service,
                )
        except DockerException as e:
            self.logger.debug(f"db import failed from {source}: {e}")
            raise DatabaseServiceDBImportFailed(self.run_on_compose_service, source) from e
        finally:
            host_staged_path.unlink(missing_ok=True)
