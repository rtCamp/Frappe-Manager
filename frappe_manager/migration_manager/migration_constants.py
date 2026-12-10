from frappe_manager.migration_manager.version import Version

MINIMUM_SUPPORTED_VERSION = Version("0.19.0")

DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS = 5
MIGRATION_BENCH_STOP_TIMEOUT_SECONDS = 100

TIMESTAMP_COLLISION_RETRY_DELAY_SECONDS = 0.001

MIGRATION_CHECK_WHITELIST_COMMANDS: list[str] = [
    "list",
    "compose",
    "self update-images",
    "migrate",
    "services migrate",
    "bake",
    "switch",
    # Disk hygiene must work on a stale install: a full disk is exactly when you cannot
    # migrate. Both prune commands are read-the-tree + delete, never touching the state
    # the migrations manage.
    "prune",
    "services prune",
    # Configures what creating the services will do, on a host that may have none yet: gating it
    # on a migration it cannot reach is a dead end (see PRE_INSTALL_COMMANDS).
    "services ports",
    # Teardown commands are NOT listed here: they declare `tolerates_broken_host` on the command
    # itself (commands/gating.py), which the same gate honours.
    #
    # `update` is NOT listed here either, on purpose: that would whitelist a REAL `fmx update` on
    # an unmigrated host too, not just its `--dry-run`. `update --dry-run` not prompting is fixed
    # narrower, in `app_callback`'s `should_check_migration` (skipped only when `asked_for_dry_run`
    # and the command is in `DRY_RUN_PLAN_COMMANDS`), which leaves a real `update` still gated.
]

MIGRATION_CHECK_WHITELIST_BENCH_COMMANDS: list[str] = ["maintenance"]

# The published reference, not the GitHub wiki: the wiki is unversioned and drifted from the
# behaviour this command actually has. Versioned under `latest/`, and `lookup/` not `reference/`:
# the unversioned `/reference/migrations/` this printed before is a 404 on the live site, and the
# page moved trees in this release.
MIGRATION_DOCS_URL = "https://opensource.rtcamp.com/Frappe-Manager/latest/lookup/migrations/"
