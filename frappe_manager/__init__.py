import os
from enum import Enum
from pathlib import Path

# FMX_HOME is the current spelling; FRAPPE_MANAGER_HOME is kept because every published
# version read it and an operator's scripts, cron entries and CI still set it. FMX_HOME wins
# when both are set, so a host moving to the new name needs no flag day.
_home_env = os.environ.get("FMX_HOME", "") or os.environ.get("FRAPPE_MANAGER_HOME", "")
CLI_DIR = Path(_home_env) if _home_env else Path.home() / "frappe"
CLI_FM_CONFIG_PATH = CLI_DIR / "fm_config.toml"
CLI_SITES_ARCHIVE = CLI_DIR / "archived"
CLI_LOG_DIRECTORY = CLI_DIR / "logs"
BENCHES_DIRNAME = "benches"
LEGACY_BENCHES_DIRNAME = "sites"
CLI_LEGACY_BENCHES_DIRECTORY = CLI_DIR / LEGACY_BENCHES_DIRNAME
_new_benches_dir = CLI_DIR / BENCHES_DIRNAME
# Resolved ONCE here, at import: commands that skip the migration gate (list, bake, switch,
# maintenance) still need a working directory on a host `services migrate` never ran on, so an
# un-migrated host (legacy folder present, new one not) keeps resolving to the old name.
CLI_BENCHES_DIRECTORY = (
    _new_benches_dir
    if _new_benches_dir.is_dir() or not CLI_LEGACY_BENCHES_DIRECTORY.is_dir()
    else CLI_LEGACY_BENCHES_DIRECTORY
)
CLI_SERVICES_DIRECTORY = CLI_DIR / "services"
CLI_CACHE_PATH = Path.home() / ".cache" / "fm"
CLI_RECENT_USED_SITES_CACHE_PATH = CLI_CACHE_PATH / "recent_sites.json"

# Container-side bench layout: the CONTRACT with the frappe Docker image
# (Docker/frappe/Dockerfile pins /workspace/frappe-bench; runtime.Dockerfile COPYs to it).
# Versioned migrations (migration_manager/migrations/migrate_*.py) deliberately do NOT
# use these: a migration is a time capsule and must keep writing the paths of its era.
CONTAINER_BENCH_DIR = "/workspace/frappe-bench"
CONTAINER_SITES_DIR = f"{CONTAINER_BENCH_DIR}/sites"
BENCH_PYTHON = f"{CONTAINER_BENCH_DIR}/env/bin/python"
COMMON_SITE_CONFIG_FILE = "common_site_config.json"
CLI_BENCH_CONFIG_FILE_NAME = "bench_config.toml"
SSL_RENEW_BEFORE_DAYS = 30
CLI_DEFAULT_DELIMETER = "__"
CLI_SITE_NAME_DELIMETER = "_"

# fm's OWN published images, as a repository prefix. Only ever compared against, never built from:
# what an operator runs is decided by the compose file and by `--app-image`, and this is how code
# tells one of fm's own images from anything else on the host.
#
# `FMX_IMAGE_PREFIX` exists for the same reason `FMX_DOCKER_IMAGE_TAG` does: a fork's CI publishes
# to its own owner (`ghcr.io/<fork>/frappe-manager-*`), so without it there is no way to run fmx
# against images built from the code under test -- the tag alone cannot reach another owner.
FM_IMAGE_PREFIX = os.environ.get("FMX_IMAGE_PREFIX") or "ghcr.io/rtcamp/frappe-manager"

# Stamped on every image `fm bake` builds, and the only way to recognise one afterwards: a baked
# image's repository and tag are whatever the operator chose, so nothing in the reference says it
# is fm's. `fm self uninstall` asks the daemon for this label rather than guessing from a name.
BAKED_LABEL = "fm.baked"


DEFAULT_EXTENSIONS = [
    "ms-python.debugpy",
    "rioj7.command-variable",
    "ms-python.python",
    "charliermarsh.ruff",
    "dbaeumer.vscode-eslint",
    "esbenp.prettier-vscode",
]


class SiteServicesEnum(str, Enum):
    frappe = "frappe"
    nginx = "nginx"
    mariadb = "mariadb"
    redis_queue = "redis-queue"
    redis_cache = "redis-cache"
    schedule = "schedule"
    socketio = "socketio"
    default_worker = "default-worker"
    short_worker = "short-worker"
    long_worker = "long-worker"
    adminer = "adminer"
    mailpit = "mailpit"


STABLE_APP_BRANCH_MAPPING_LIST = {
    "frappe": "version-16",
    "erpnext": "version-16",
    "hrms": "version-16",
}

# The shared mariadb engine. Pinned to what Frappe's own CI tests against on the
# branch above (frappe/.github/workflows/_base-server-tests.yml), which is the real
# statement of support: the soft bounds in frappe/database/mariadb/setup_db.py warn
# below 10.6 and above 11.8. The reference itself lives in templates/compose.images.yml,
# the one file dependabot updates; this is its tag, for code that needs the version.
MARIADB_IMAGE = "mariadb:11.8"

# Commands that must not trigger the first-install prefetch of the stock image set.
# The prefetch exists so a first `fm create` does not stall halfway through pulling
# frappe, nginx, two redis, mariadb, nginx-proxy, mailpit and adminer. `fm bake` runs
# none of those: it builds an image, pulling only the base image it is told to build
# FROM. On a CI runner that prefetch is a per-job tax for images the job never runs.
STOCK_IMAGE_PREFETCH_SKIP_COMMANDS: frozenset[str] = frozenset({"bake"})

# Commands that only OBSERVE fm's state: they read configs and container states and
# mutate nothing. Two behaviors key off this set, and they must stay a pair:
# - they hold no lock, so they keep working DURING a migration (mid-cutover is exactly
#   when an operator wants to peek at what is happening);
# - they never auto-start the global stack (an observer that boots infrastructure is
#   not an observer -- and lock-free, it would boot the half-renamed stack mid-cutover).
# Keyed by full command path ("ssl list"), matching app_callback's get_full_command_path.
OBSERVE_ONLY_COMMANDS: frozenset[str] = frozenset(
    {"list", "info", "logs", "services info", "ssl list", "apps list", "domain list", "tools status"}
)

# Commands whose `--dry-run` must skip `entrypoint_checks` and the stock-image prefetch:
# `entrypoint_checks` CREATES the shared stack (mariadb, postgres, nginx-proxy) on a
# never-installed host, and STARTS it on a stopped one, regardless of any flag it is passed --
# measured live, `fmx prune nope --dry-run` minted real DB secrets and left `fm_nginx-proxy`
# running before dying on "bench not found". `services migrate`/`services prune` carry the same
# bug for a sharper reason: at the root group, `ctx.invoked_subcommand` is "services" either way,
# never "migrate" -- so `entrypoint_checks(start=invoked_command != "migrate")` always resolves
# `start=True` for both of them, and a never-installed host was measured minting secrets and a
# subnet before either command's own (already-correct) dry-run body ever ran. Keyed by full
# command path, matching OBSERVE_ONLY_COMMANDS above. `ssl ca remove` is included for the same
# reason it is named in the design that approved this set, even though it is ALSO exempt from
# `entrypoint_checks` by the `tolerates_broken_host` route (`ca_command` is a `BrokenHostGroup`
# -- see commands/ssl/ca/__init__.py), so its membership here is about the config write below.
#
# `delete` and `self uninstall` were left off on the reasoning that `BrokenHostCommand` already
# skips `entrypoint_checks` for them. It does, but this set ALSO gates the `export_to_toml()`
# write-back, and measured on a bare FMX_HOME both of them minted an fm_config.toml under
# `--dry-run` while the other five did not -- the exact mutation the comment at that call site
# says a dry run promises not to make.
DRY_RUN_PLAN_COMMANDS: frozenset[str] = frozenset(
    {
        "create",
        "prune",
        "update",
        "migrate",
        "delete",
        "self uninstall",
        "ssl ca remove",
        "services migrate",
        "services prune",
    }
)

# Commands that must run BEFORE a host has any services, because they configure what creating
# them will do. Exempt from the stock-image prefetch and from `entrypoint_checks`: `fm services
# ports` exists for the host whose first install cannot get past a busy port, and creating the
# stack to change the port it is created with would fail for the port being busy.
PRE_INSTALL_COMMANDS: frozenset[str] = frozenset({"services ports"})

# The two commands that RUN migrations. Everything gating on "is this a migration?"
# reads this one set: the host lock (they take it EXCLUSIVE in the executor instead of
# SHARED in the callback) and the pre-rename escape hatch in the services manager.
MIGRATION_COMMANDS: frozenset[str] = frozenset({"migrate", "services migrate"})

# Command families (matched on the FIRST token of the full command path) that never
# auto-start a stopped global stack: `services`/`self` act ON the stack and must be able
# to run against one that was deliberately stopped, and `compose` is a diagnostic
# passthrough that must report a stopped stack as stopped. Observers are the other
# exemption, via OBSERVE_ONLY_COMMANDS above.
STACK_AUTOSTART_EXEMPT_PREFIXES: frozenset[str] = frozenset({"services", "self", "compose"})


class EnableDisableOptionsEnum(str, Enum):
    enable = "enable"
    disable = "disable"


class EventStreamFormat(str, Enum):
    """Wire formats `fm --events` can stream in.

    A value, not a bare switch, because the flag names a FORMAT the way cargo's
    `--message-format` and compose's `--progress` do: a second encoding is then a new member
    rather than a second flag. Only one exists today.
    """

    json = "json"


class ProgressMode(str, Enum):
    """How progress is drawn.

    A mode rather than a verbosity level, which is how docker compose and cargo settle the same
    question: whether to animate depends on who is reading, not on how much detail they asked
    for. `auto` sniffs, and sniffing gets the piped and CI cases wrong often enough that the
    other two members exist to overrule it in both directions.
    """

    auto = "auto"
    plain = "plain"
    none = "none"


class TelemetryProviderEnum(str, Enum):
    """APM backends `fm telemetry` can act on.

    One value today, but it is the command's positional argument rather than a flag so a
    second backend is a new member here and nothing else: `fm telemetry enable BENCH otel`.
    Encoding the provider in the flag name instead (the retired `fm update --newrelic`) meant
    every backend added its own pair of booleans to a command that already carried twelve.
    """

    newrelic = "newrelic"
