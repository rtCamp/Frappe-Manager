"""
Migration for v1.0.0.

This squashes the never-released v0.21.0 development migration into v1.0.0's own work, so a
reader sees one coherent story instead of wondering why one migration does two unrelated
families of thing.

v0.20.0 DID ship and is the latest PyPI release, so real installs ARE stamped at it: its
own migration stays a separate step in the chain and runs before this one. An upgrader
therefore arrives here with compose files already carrying `x-version: 0.20.0` and v0.20.0
image tags, not the v0.19.0 ones this file was first written against. Nothing else moves a
bench off those image tags, which is why `_rewrite_bench_files` re-tags them here.

Admin tools: Adminer 4 → 5 with the FM login plugin.

- adminer image: adminer:4 → adminer:5 (upstream revived; ships the pure-PHP
  redis driver used by the plugin)
- drops the ADMINER_DEFAULT_SERVER env — login targets are now discovered at
  request time by the plugin from the mounted sites directory
- adds read-only bind mounts: sites dir (live credentials) and configs/adminer
  (plugin dir mounted over the container's plugins-enabled)
- places configs/adminer/000-fm-login.php — one-click login cards for each
  site database and the bench redis instances, plus the stock manual form

Real client IPs + JSON access logs (bench nginx):

- places configs/nginx/conf/custom/real-ip.conf so bench nginx restores the
  visitor's address from X-Real-IP for traffic arriving from the fm frontend
  network, instead of logging and rate limiting everything as the proxy's IP
- deletes the generated configs/nginx/conf/conf.d/default.conf so the nginx
  entrypoint re-renders it from the new image template, which logs JSON in the
  same format as the global proxy
- moves configs/nginx/conf/custom/upload-limit.conf from one flat, bench-wide
  file to one configs/nginx/conf/custom/<site>/upload-limit.conf per site, but
  only once the bench's nginx conf already serves one server block per site
  (same probe as the auth move below); a conf that does not is left on the
  flat file, which every template version includes

HTTP basic auth (bench nginx):

- moves the old top-level admin_tools_username / admin_tools_password keys in
  bench_config.toml into the new [auth] table (web = false, tools = true), the
  single credential pair that now drives both auth surfaces
- drops the renamed configs/nginx/conf/http_auth/<bench>-admin-tools.htpasswd;
  the new <bench>.htpasswd is written on the next start

Global database engine:

- moves global-db from mariadb:10.6, which reached end of life on 2026-07-06, to
  the tag frappe's own CI tests against, and lets the image entrypoint upgrade the
  system tables via MARIADB_AUTO_UPGRADE

SSL configuration:

- relocates the top-level ``ssl_certificates`` array and ``dns_providers`` table that 0.19
  wrote into ``[ssl].certificates`` and ``[ssl].dns_providers``, where the loader looks
- renames ``[ssl].dns_challenge_providers`` to ``[ssl].dns_providers``
- moves any credential stored on a certificate into the ``[ssl].dns_providers`` set
  labelled ``cloudflare``, and drops the issuance bookkeeping certificates no longer carry
- relocates the global ``[cloudflare]`` table in fm_config.toml into
  ``[ssl.dns_providers.cloudflare]``, so both scopes store labelled credential sets

Schema ledger:

- renames `[migration_state]` to `[schema]`, and its `migrated_to` key to `version`, in both
  bench_config.toml and the global fm_config.toml
- the global side additionally folds a leftover `system_migrated_to` into `version`

Global service rename: the compose service `global-db` becomes `mariadb` and
`global-nginx-proxy` becomes `nginx-proxy`; the shared networks and a named data volume
drop the `global` token the same way. Engine names are the point: a postgres or traefik
sibling can then arrive as a new service instead of forcing another rename. Nothing legacy
survives -- fm after this migration only knows the new names.

What has to move together, and why the order is what it is:

- `global-db` is not a label, it is the ADDRESS every site dials: `db_host` in each
  `site_config.json`. So the service rename and the site-config rewrite are one atomic
  cutover; done separately, every bench on the host is down until the other half lands.
- docker can neither rename a network nor a volume, and two networks cannot hold the
  same subnet. So: every bench's containers come DOWN (removed, not stopped -- removed
  containers are what frees the old networks), the old stack and its networks are
  removed, and the new stack recreates the networks with the SAME subnets read off the
  old compose (bench `real-ip.conf` trusts that subnet; it must not drift).
- If the datadir is a named volume rather than a bind mount (new macOS installs by
  default, or a legacy pre-bind-mount install on either OS) it lives in the
  `services_fm-global-db-data` volume; its content is copied into `fm-mariadb-data` while
  everything is stopped. The engine upgrade already ran in place on that old volume by this
  point (see `migrate_services`), so the copy carries forward ALREADY-upgraded data -- the
  old volume is kept as a convenience, not a rollback path, and reported as safe to remove;
  the real way back is whatever `_backup_global_db_before_upgrade` captured before the
  upgrade touched anything.
- Every bench's compose files reference the shared networks as `external`, so they are
  rewritten in the same window; benches that were running are brought back up on the
  new names.

All per-install work happens in `migrate_services`, for EVERY bench, targeted or not: a
partial cutover (one bench renamed, the stack not, or the reverse) leaves benches down.
`migrate_bench` re-applies the same per-bench rewrite idempotently, so a bench that was
missed (restored from backup, or migrated later by the bench gate) heals when its own
migration runs, and the executor's version stamping keeps its usual meaning.

The admin-tools/config work above runs FIRST inside `migrate_bench`/`migrate_services`,
then the service rename; rollback reverses that, undoing the rename before the
admin-tools/config work, since the rename ran last.
"""

import contextlib
import filecmp
import gzip
import io
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tarfile
import threading
import time
import zlib
from collections.abc import Iterator, MutableMapping, MutableSequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, cast

import tomlkit
import typer
from ruamel.yaml import YAML

from frappe_manager import (
    BENCHES_DIRNAME,
    CLI_DEFAULT_DELIMETER,
    CLI_DIR,
    CLI_FM_CONFIG_PATH,
    CLI_LEGACY_BENCHES_DIRECTORY,
    CLI_SERVICES_DIRECTORY,
    FM_IMAGE_PREFIX,
    MARIADB_IMAGE,
)
from frappe_manager.docker import DOCKER_LINE_NOISE, DockerClient, DockerException
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.migration_manager.migration_base import MigrationBase, step
from frappe_manager.migration_manager.migration_constants import DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS
from frappe_manager.migration_manager.migration_exceptions import MigrationExceptionInBench, TerminalRollbackFailure
from frappe_manager.migration_manager.migration_helpers import MigrationBench, MigrationBenches
from frappe_manager.migration_manager.restore_manifest import (
    record_datadir_backup,
    record_dump_backup,
    record_volume_backup,
    replace_with_compressed_datadir_backup,
    replace_with_compressed_volume_backup,
)
from frappe_manager.migration_manager.version import Version
from frappe_manager.output_manager.context_managers import spinner
from frappe_manager.output_manager.plan import Fact, Hint, Size
from frappe_manager.services_manager.database_service_manager import DatabaseServerServiceInfo, MariaDBManager
from frappe_manager.services_manager.services_exceptions import DatabaseServiceStartTimeout
from frappe_manager.site_manager.bench_config import (
    FMBenchEnvType,
    REMOVED_CONFIG_KEYS,
    REMOVED_CONFIG_TABLES,
    RestartPolicyEnum,
    read_sites_on_disk,
    resolve_primary_site,
)
from frappe_manager.ssl_manager import DNS_PROVIDER, LETSENCRYPT_PREFERRED_CHALLENGE, SUPPORTED_SSL_TYPES
from frappe_manager.ssl_manager.dns_provider import DNSProviderConfig
from frappe_manager.utils import toml_document
from frappe_manager.utils.atomic_write import write_text_atomic
from frappe_manager.utils.config_keys import coerce_enum_repr
from frappe_manager.utils.datadir_park import clear_marker, write_marker
from frappe_manager.utils.docker import run_command_with_exit_code
from frappe_manager.utils.helpers import ImageRef, get_container_name_prefix, get_template_path, upstream_images
from frappe_manager.utils.prune import dir_size, format_size
from frappe_manager.utils.site import host_bench_dir, loaded_image_tag, stock_image_present


# fm depends on ruamel-yaml, not PyYAML: a PyYAML dependency here would make this whole module
# unimportable on a clean install, which the discovery layer turns into a silently skipped
# migration rather than an error.
def _load_yaml(text: str):
    return YAML().load(text) or {}


def _dump_yaml(doc) -> str:
    buffer = io.StringIO()
    YAML().dump(doc, buffer)
    return buffer.getvalue()


# Dropped from the engine command list: it was only ever needed on MariaDB
# 10.6.1 to 10.6.5, where innodb_read_only_compressed defaulted to ON and frappe's
# COMPRESSED core tables became read-only. The engine defaults it off again from
# 10.6.6 onward, so on any tag fm now pins it is a no-op.
STALE_ENGINE_FLAG = "--skip-innodb-read-only-compressed"

# Scratch path INSIDE the engine container, not on the host: the dump is written
# there and copied out with `compose cp`, which needs no extra bind mount and
# leaves nothing behind once the container is recreated.
CONTAINER_TMP = Path("/tmp")  # noqa: S108

# Below this much free space, writing a pre-upgrade copy or archive risks spending a struggling
# host's last bytes on backup machinery that is itself optional (`--skip-db-backup` exists for
# exactly this). Checked both choosing a tier and while a copy/archive is being written.
DISK_SAFETY_FLOOR_BYTES = 512 * 1024 * 1024

# How much of the datadir gzip samples to estimate an archive's size, rather than assume a
# ratio: InnoDB pages and bookkeeping files compress very differently, and which dominates is a
# property of the actual data, not something safe to guess.
ARCHIVE_SAMPLE_BYTES = 64 * 1024 * 1024

# Hundreds of megabytes of real disk, measured against the published mariadb manifests -- the
# one figure a LOCAL `docker image inspect` cannot give for an image this host has never
# pulled: its real size lives in the registry, and building a plan must never call out to it.
ESTIMATED_MISSING_IMAGE_BYTES = 400 * 1024 * 1024

# Container writable layers, fmx's own logs, index-rebuild temp space while a dump reloads --
# unbounded in principle (a bigger schema rebuilds bigger indexes), small in practice. A
# constant headroom, not a measurement: none of this is cheap or reliable to measure ahead of
# the restore that would actually need it.
RESTORE_HEADROOM_OTHER_BYTES = 256 * 1024 * 1024

# information_schema.tables rows for these are expected to differ across a major-version
# upgrade even when every bench database is untouched, so the rollback's pre/post comparison
# (database list, tables, row counts) excludes them rather than failing on engine-internal drift.
ENGINE_SYSTEM_SCHEMAS = frozenset({"information_schema", "mysql", "performance_schema", "sys"})

# Bounds the SUBPROCESS CALL for `compose.stop(services=["global-db"], timeout=120)`, forward
# (the engine-upgrade stop, ahead of the pre-upgrade copy) and in the rollback ladder alike:
# `timeout` above is compose's OWN `--timeout` grace period for the container; this is the wall
# clock fmx itself waits for `docker compose stop` to return. Set comfortably ABOVE that grace,
# not equal to it, so a stop that genuinely takes the full 120s to shut down cleanly is never
# mistaken for a hang -- only a `docker compose stop` that never returns at all is, which is
# exactly the shape M10 proved can happen against a crash-looping container.
ENGINE_STOP_EXEC_TIMEOUT_SECONDS = 150

# Bounds `compose.up(..., force_recreate=True, pull="missing")` wherever the rollback ladder
# recreates the engine: a cache miss on `old_image` pulls it from the registry first, which can
# legitimately take minutes on an ordinary link. 10 minutes covers a cold pull of one image
# without mistaking it for a hang, while still being finite -- the worst place in fmx for
# `docker compose up` to simply never return, because the host is already down.
COMPOSE_RECREATE_EXEC_TIMEOUT_SECONDS = 600

# Bounds the admin-tools compose's one-off `pull` in `_start_bench` (adminer, re-pointed by this
# migration): the failure itself is already suppressed as best-effort, but a HANG is not a
# failure, so it still needs a bound to let the suppress do its job. A real pull over a slow
# link is minutes, not seconds.
ADMIN_TOOLS_PULL_EXEC_TIMEOUT_SECONDS = 600

# `_volume_free_bytes` spins up a throwaway alpine container to run `df`, called from the
# disk-watch loop every 2s while a volume backup copy writes -- a one-shot probe, never the
# copy itself. Unbounded, a wedged daemon hangs the PROBE instead of the copy, which silently
# stops the floor check while bytes keep landing: the opposite of what the watch exists for.
# 15s is ample for a `df` against an empty probe volume; only a genuine hang needs this.
VOLUME_FREE_BYTES_PROBE_EXEC_TIMEOUT_SECONDS = 15

# Bounds the `df` PROBE run inside the ALREADY-RUNNING engine container while the deepest
# rollback rung's dump reload is in flight -- the live counterpart of
# `VOLUME_FREE_BYTES_PROBE_EXEC_TIMEOUT_SECONDS`'s throwaway probe, used instead of
# `shutil.disk_usage` whenever the datadir is a named volume rather than a host bind mount (a
# volume lives inside the Docker Desktop VM on macOS, unreachable from this host process). Same
# reasoning: unbounded, a wedged daemon hangs the PROBE and silently stops the floor check while
# the load keeps consuming the last bytes, which is the opposite of what the watch is for.
LIVE_ENGINE_FREE_BYTES_PROBE_EXEC_TIMEOUT_SECONDS = 15

# Stand-in for a direct pre-upgrade datadir measurement, used ONLY when one is not available
# (the datadir/volume copy was skipped but an engine dump still exists -- see
# `_upgrade_global_db_engine`'s `skip_dump` branch). A SQL dump is TEXT; loading it rebuilds an
# InnoDB datadir with indexes, page overhead and redo/undo activity, routinely well over the
# dump's own compressed size -- comparing free space against the dump's size alone would pass a
# load that still wedges the way the captured hang did. 3x is a deliberately generous guess
# standing in for that growth, not a derivation: prefer the real measurement whenever it exists.
DUMP_RELOAD_SIZE_FALLBACK_MULTIPLIER = 3

# `.ibd` tablespace files are not always a whole number of INNODB_PAGE_SIZE: a table created
# ROW_FORMAT=COMPRESSED gets a zip page sized by KEY_BLOCK_SIZE (1/2/4/8/16 KB, defaulting to
# half the page size when unset), and fmx guarantees nothing about the page size itself either
# -- the conf tree is a host-side bind mount an operator can edit, so a restored foreign datadir
# can carry any page size from 4K to 64K. Every legal shape -- compressed or not, default page
# size or not -- is still a multiple of the smallest legal KEY_BLOCK_SIZE, 1 KB: a length that
# is not even a multiple of THAT is a file the copy caught mid page-write, not a complete one.
INNODB_MIN_BLOCK_SIZE_BYTES = 1024

# mariadb-upgrade's own version-stamp file, renamed `mysql_upgrade_info` -> `mariadb_upgrade_info`
# in MariaDB 11.0. fm's target engine is 11.8, so any datadir/volume THIS migration (or a prior,
# halted run of it) already upgraded carries the NEW name only -- checked first -- while one
# still on 10.6 carries the old name. Checking a single hardcoded name silently read as "no
# stamp, not upgraded" on every 11.x datadir, which is exactly the datadir this check exists to
# recognise as already-moved.
UPGRADE_INFO_FILENAMES = ("mariadb_upgrade_info", "mysql_upgrade_info")


def _major_minor(text: str) -> tuple[int, int] | None:
    match = re.search(r"(\d+)\.(\d+)", text)
    return (int(match.group(1)), int(match.group(2))) if match else None


@dataclass
class _EngineUpgradeRollbackState:
    """Set as soon as the engine is confirmed stopped, read back by the rollback ladder.
    `datadir`/`datadir_backup` is the bind-mount shape, `volume`/`volume_backup` the
    named-volume one (macOS, or a legacy Linux install predating the bind mount); only one
    pair is ever set. A backup field is None when `--skip-db-backup` was in effect, OR when
    the engine is already stopped but the pre-upgrade copy itself has not completed (or
    failed) yet -- the ladder's dump-reload rung exists for exactly that gap.
    """

    datadir: Path | None
    datadir_backup: dict | None
    volume: str | None = None
    volume_backup: dict | None = None
    pre_upgrade_record: dict | None = None
    dump_path: Path | None = None
    old_image: str = ""
    # True only once the NEW image has actually been pointed at this datadir/volume (the
    # `compose.up` that follows the pre-upgrade copy): a disk-gate or other refusal between
    # the stop and that point leaves this False, which tells the ladder the datadir is still
    # the untouched pre-upgrade one and needs no rollback at all -- parking and reloading it
    # would destroy the one good copy to "recover" data that was never put at risk.
    new_image_started: bool = False


# The label a certificate that names no `dns_provider` resolves to, at bench scope then global.
# Credentials relocated by this migration land there, which is where they were already being read
# from, so issuance and renewal keep working across the move.
DEFAULT_DNS_LABEL = "cloudflare"

# Keys 0.20 stopped storing on a certificate. `email` belongs to the credential set, and the rest
# was issuance bookkeeping the certificate files on disk already answer for. Mirrors
# RETIRED_CERTIFICATE_KEYS, which the model drops on read; here they go off disk for good.
DEAD_CERTIFICATE_KEYS = (
    "email",
    "status",
    "cert_path",
    "key_path",
    "issued_date",
    "last_renewal_attempt",
    "toml_exclude",
)

ADMINER_VOLUMES = [
    "./workspace/frappe-bench/sites:/fm-sites:ro",
    "./configs/adminer:/var/www/html/plugins-enabled:ro",
]

# Old -> new, at every layer. The compose network KEYS differ from the docker network
# NAMES (`name:` fields), so both mappings are spelled out rather than derived.
SERVICE_RENAMES = {"global-db": "mariadb", "global-nginx-proxy": "nginx-proxy"}
CONTAINER_RENAMES = {"fm_global-db": "fm_mariadb", "fm_global-nginx-proxy": "fm_nginx-proxy"}
NETWORK_KEY_RENAMES = {"global-frontend-network": "frontend-network", "global-backend-network": "backend-network"}
NETWORK_NAME_RENAMES = {
    "fm-global-frontend-network": "fm-frontend-network",
    "fm-global-backend-network": "fm-backend-network",
}
OLD_VOLUME_KEY = "fm-global-db-data"
NEW_VOLUME_KEY = "mariadb-data"
NEW_VOLUME_NAME = "fm-mariadb-data"
# compose prefixes an unnamed volume with the project (the services directory name), so
# the on-daemon name of the old volume carries `services_`; both spellings are checked.
OLD_VOLUME_CANDIDATES = ("services_fm-global-db-data", "fm-global-db-data")
# NEW compose network key -> OLD daemon network name, for the pre-deletion subnet capture.
NEW_KEY_TO_OLD_NETWORK = {
    "frontend-network": "fm-global-frontend-network",
    "backend-network": "fm-global-backend-network",
}

# Real benches deployed before fm's vhost.d BLOCK markers existed hold this exact unmarked text
# as the whole vhost.d file body (`_LEGACY_RE` below is `re.escape()` of it) -- the three comment
# lines are a content-addressed identifier and must survive verbatim even though the body fm now
# writes moved to `$fm_client_scheme`/`$fm_https_suffix`. One character of drift here breaks
# legacy-block removal on every one of them.
_LEGACY_HTTPS_REDIRECT_CONFIG = """# Enable HTTPS redirect for this domain only
# This domain has a valid SSL certificate
# Internal service API calls allowed over HTTP (Cookie header lost on redirect)
set $redirect_to_https 0;
if ($scheme = http) {
    set $redirect_to_https 1;
}
if ($uri ~ ^/api/method/frappe\\.realtime\\.) {
    set $redirect_to_https 0;
}
if ($redirect_to_https = 1) {
    return 301 https://$host$request_uri;
}
"""

_LEGACY_RE = re.compile(re.escape(_LEGACY_HTTPS_REDIRECT_CONFIG.strip("\n")) + r"\n?")

# What `ensure_fm_nginx_confs()` (site.py) writes for a flat or per-site upload-limit conf; used
# to tell an fm-generated file from an operator's hand-edited one before deleting it.
_UPLOAD_LIMIT_CONF_RE = re.compile(r"^client_max_body_size \S+;\n$")

# Same probe `Bench.nginx_conf_serves_per_site()` runs against a rendered default.conf: present
# only once the bench's nginx image template includes each site's own drop-in directory.
_PER_SITE_CUSTOM_INCLUDE_RE = re.compile(r"include\s+/etc/nginx/custom/[^*\s;]+/\*\.conf\s*;")


def rewrite_global_db_service(engine: MutableMapping, image: str = MARIADB_IMAGE) -> None:
    """Point a global-db compose service at ``image``, in place.

    Pure and idempotent so the compose surgery can be reasoned about (and tested)
    without Docker: applying it twice is the same as applying it once.

    - the stale compressed-tables flag goes, since the engine defaults it off from
      10.6.6 onward
    - MARIADB_AUTO_UPGRADE is added, but never overwritten: an operator who set it
      to 0 deliberately keeps that choice
    - every other key is left exactly as found
    """
    engine["image"] = image

    command = engine.get("command")
    if command and STALE_ENGINE_FLAG in command:
        command.remove(STALE_ENGINE_FLAG)

    environment = engine.get("environment")
    if environment is None:
        # Without an environment mapping there is nowhere to put the auto-upgrade
        # switch, and the engine would boot on the new version with the previous
        # one's system tables. Create it rather than silently skip.
        environment = {}
        engine["environment"] = environment
    environment.setdefault("MARIADB_AUTO_UPGRADE", 1)


def _carryable_email(value: object) -> bool:
    """Whether ``[ssl.dns_providers]`` can hold this address.

    The certificate models never had an email field after 0.19, so an ``email`` on a
    certificate entry has gone unvalidated for two releases and can be anything, including
    the ``someone@bench.local`` shape a hand edit produces. The credential set validates it
    as an email address, so writing one it rejects would turn a bench whose config merely
    holds a stale key into one that cannot be loaded at all. The credential itself is what
    keeps DNS-01 working; the address only accompanies a Global API Key, and is re-enterable
    with ``fm ssl dns-config cloudflare --email``.
    """
    try:
        DNSProviderConfig(email=str(value))
    except ValueError:
        return False
    return True


def _rename_keys(mapping, renames: dict) -> None:
    """Rename dict keys in place, preserving the order of every key.

    ruamel round-trips comments attached to keys; rebuilding the mapping key by key keeps
    untouched entries (and a user's own additions) exactly where they were.
    """
    if not mapping:
        return
    entries = [(renames.get(key, key), mapping[key]) for key in list(mapping.keys())]
    for key in list(mapping.keys()):
        del mapping[key]
    for key, value in entries:
        mapping[key] = value


def _rename_service_networks(service: dict, renames: dict) -> None:
    """A service's `networks` is a list in the services compose and a mapping in bench
    composes; both shapes appear in the wild, so both are handled."""
    networks = service.get("networks")
    if networks is None:
        return
    if isinstance(networks, list):
        service["networks"] = [renames.get(n, n) for n in networks]
    else:
        _rename_keys(networks, renames)


# The 1.0.0 nginx image's template resolves these names at config parse time. A bench created
# before 1.0.0 carries only its site-name alias, so moving it onto the 1.0.0 images without
# adding these leaves nginx dead in a restart loop on `host not found in upstream "frappe-site"`
# and the whole bench serving 503.
SITE_NETWORK_ALIASES = {"frappe": "frappe-site", "nginx": "nginx-site", "socketio": "socketio-site"}


def _add_site_network_aliases(services: MutableMapping) -> bool:
    """Give each 1.0.0 service its site-network alias; returns whether anything changed.

    Additive: an existing alias list keeps every entry it already had, because a bench's own
    site name is published there too and dropping it would break the site's self-calls.
    """
    changed = False

    for service_name, alias in SITE_NETWORK_ALIASES.items():
        service = services.get(service_name)
        if not isinstance(service, MutableMapping):
            continue

        networks = service.get("networks")
        if not isinstance(networks, MutableMapping):
            continue

        site_network = networks.get("site-network")
        if site_network is None:
            site_network = {}
            networks["site-network"] = site_network
        if not isinstance(site_network, MutableMapping):
            continue

        aliases = site_network.setdefault("aliases", [])
        if alias not in aliases:
            aliases.append(alias)
            changed = True

    return changed


# 1.0.0 resolves a bench's own domains through the proxy, via `extra_hosts` on the shared
# frontend network (`bench_docker.generate_compose`). A pre-1.0.0 bench only reaches its own
# site through the site-name alias its nginx publishes, and the next `generate_compose`
# REPLACES that alias list -- so without this the first ordinary `fm update`/`fm ssl add`
# after a migration kills every server-side self-call (PDF, OAuth, get_url) while public
# traffic keeps answering 200.
FRONTEND_NETWORK_KEY = "frontend-network"
FRONTEND_NETWORK_NAME = "fm-frontend-network"


def _attach_frontend_network(compose_data: MutableMapping, extra_hosts: list[str]) -> bool:
    """Put every backend service on the shared frontend network and point its own domains at
    the proxy; returns whether anything changed.

    Membership is decided by the service already being on `backend-network` (frappe, schedule,
    the workers) or being socketio, which is what the 1.0.0 templates attach.
    """
    changed = False
    services = compose_data.get("services") or {}

    for service_name, service in services.items():
        if not isinstance(service, MutableMapping):
            continue
        networks = service.get("networks")
        if not isinstance(networks, MutableMapping):
            continue
        if "backend-network" not in networks and service_name != "socketio":
            continue

        if FRONTEND_NETWORK_KEY not in networks:
            networks[FRONTEND_NETWORK_KEY] = None
            changed = True
        if extra_hosts and service.get("extra_hosts") != extra_hosts:
            service["extra_hosts"] = list(extra_hosts)
            changed = True

    if changed:
        top = compose_data.setdefault("networks", {})
        if isinstance(top, MutableMapping) and FRONTEND_NETWORK_KEY not in top:
            top[FRONTEND_NETWORK_KEY] = {"name": FRONTEND_NETWORK_NAME, "external": True}

    return changed


def rewrite_compose_for_rename(compose_data: dict) -> bool:
    """Apply every rename to one loaded compose document; returns whether anything changed.

    Handles the services compose and the three bench composes alike: only the keys that
    are present get touched, everything else (subnets, env, secrets, user additions) is
    left byte-identical.
    """
    changed = False

    services = compose_data.get("services") or {}
    for service in services.values():
        if isinstance(service, dict):
            container = service.get("container_name")
            if container in CONTAINER_RENAMES:
                service["container_name"] = CONTAINER_RENAMES[container]
                changed = True
            if service.get("networks"):
                before = repr(service.get("networks"))
                _rename_service_networks(service, NETWORK_KEY_RENAMES)
                changed = changed or repr(service.get("networks")) != before
            # The macOS mariadb service mounts the data volume by its compose KEY.
            volumes = service.get("volumes")
            if isinstance(volumes, list):
                for i, mount in enumerate(volumes):
                    if isinstance(mount, str) and mount.startswith(f"{OLD_VOLUME_KEY}:"):
                        volumes[i] = f"{NEW_VOLUME_KEY}:" + mount.split(":", 1)[1]
                        changed = True
    if any(old in services for old in SERVICE_RENAMES):
        _rename_keys(services, SERVICE_RENAMES)
        changed = True

    networks = compose_data.get("networks")
    if networks:
        if any(old in networks for old in NETWORK_KEY_RENAMES):
            _rename_keys(networks, NETWORK_KEY_RENAMES)
            changed = True
        for network in networks.values():
            if isinstance(network, dict) and network.get("name") in NETWORK_NAME_RENAMES:
                network["name"] = NETWORK_NAME_RENAMES[network["name"]]
                changed = True

    volumes = compose_data.get("volumes")
    if volumes and OLD_VOLUME_KEY in volumes:
        _rename_keys(volumes, {OLD_VOLUME_KEY: NEW_VOLUME_KEY})
        # An explicit name pins the on-daemon volume to a project-independent, clean
        # name; without it compose would prefix the key with the directory name again.
        volumes[NEW_VOLUME_KEY] = {"name": NEW_VOLUME_NAME}
        changed = True

    return changed


# acme.sh persists the webroot path it was given at `--issue` time in the cert's own conf file
# and reads it back on `--renew`, which passes no `-w` of its own -- so a conf this migration
# misses keeps a renewal aimed at a bench directory that no longer exists, failing silently at
# the NEXT renewal rather than now.
# The quotes are acme.sh's own shell-sourcing detail, not a format it promises: matched
# optionally so a conf written without them is still found.
_ACMESH_WEBROOT_RE = re.compile(r"^Le_Webroot=(['\"]?)([^'\"\n]*)\1$", re.MULTILINE)


def _rewrite_old_path_prefix(value: str, old_prefix: str, new_prefix: str) -> str | None:
    """`value` rewritten onto `new_prefix` if it IS `old_prefix` or sits under it; None
    otherwise, so a caller can tell "nothing to do" from "rewrote to the same string"."""
    if value == old_prefix:
        return new_prefix
    if value.startswith(old_prefix + os.sep):
        return new_prefix + value[len(old_prefix) :]
    return None


def _rewrite_prefixed_strings(node: object, old_prefix: str, new_prefix: str) -> bool:
    """Walk a tomlkit (or plain) mapping/list IN PLACE, rewriting every string leaf that sits
    under `old_prefix`; returns whether anything changed. Generic over shape so one pass covers
    every `[deployments]` dump path (`current`, `previous`, each `history[]` row) without
    hardcoding which key holds one -- and touches nothing that is not that exact path shape.
    """
    if isinstance(node, MutableMapping):
        items = list(node.items())
    elif isinstance(node, MutableSequence):
        items = list(enumerate(node))
    else:
        return False

    changed = False
    for key, value in items:
        if isinstance(value, str):
            rewritten = _rewrite_old_path_prefix(value, old_prefix, new_prefix)
            if rewritten is not None:
                node[key] = rewritten
                changed = True
        elif isinstance(value, (MutableMapping, MutableSequence)):
            changed = _rewrite_prefixed_strings(value, old_prefix, new_prefix) or changed
    return changed


def _rewrite_acmesh_webroot_text(text: str, old_prefix: str, new_prefix: str) -> str | None:
    """The rewritten conf text if its `Le_Webroot` sits under `old_prefix`; None when the conf
    has no `Le_Webroot` line or names somewhere else (the shared proxy's own webroot, an
    unrelated domain) -- a conf this migration must never touch."""
    match = _ACMESH_WEBROOT_RE.search(text)
    if match is None:
        return None
    rewritten_value = _rewrite_old_path_prefix(match.group(2), old_prefix, new_prefix)
    if rewritten_value is None:
        return None
    start, end = match.span(2)
    return text[:start] + rewritten_value + text[end:]


def _bench_dirs_identical(a: Path, b: Path) -> bool:
    """Deep, content-based equality between two bench directories (never mtime/size alone,
    which `filecmp.dircmp`'s own same/diff split uses) -- the only safe basis for a resumed
    move to discard one copy as redundant instead of refusing."""
    comparison = filecmp.dircmp(a, b)
    if comparison.left_only or comparison.right_only or comparison.funny_files:
        return False
    if any(not filecmp.cmp(a / name, b / name, shallow=False) for name in comparison.common_files):
        return False
    return all(_bench_dirs_identical(a / name, b / name) for name in comparison.common_dirs)


class MigrationV100(MigrationBase):
    version = Version("1.0.0")
    # Every step below carries a `@step` declaration -- see migration_base.declares_every_step --
    # which is what lets the plan's steps list name what each step does, and the `untouched`
    # section claim an area nothing here touches.
    declares_every_step = True
    # The bench checklist's per-bench child rows: `migrate_bench`'s calls, in CALL order
    # (pinned by test_bench_checklist). Row order comes from this tuple, not the declarations'
    # `order` ints -- those carry plan positions, and `_cap_container_logs` sits at 11 there,
    # between the services steps that share its other call site.
    bench_checklist_steps = (
        "_admin_tools_and_config_bench",
        "_service_rename_bench",
        "_cap_container_logs",
        "_apply_bench_compose_drift",
        "_republish_site_map",
    )

    def init(self):
        super().init()
        # Benches that were up before the cutover; only these are brought back.
        self._was_running: set[str] = set()
        # False until the rename's own bench/stack teardown loop actually begins: a run that
        # fails earlier (the global-db pre-upgrade disk gate, the pullable-images preflight)
        # never took anything down, so the rollback must not tear the host down either --
        # that would turn a REFUSAL (nothing touched) into the exact outage a halt is for.
        self._rename_started = False
        # True only once `_move_benches_directory` actually moved bytes (never on a no-op
        # re-run) -- the undo's own guard against reversing a move that never happened.
        self._benches_moved = False
        # Daemon-truth subnets of the OLD networks, captured before anything is deleted;
        # keyed by the NEW compose network key. The rollback needs them too.
        self._old_subnets: dict[str, str | None] = {}
        # The proxy's address before the rename; every bench's `extra_hosts` already names it.
        self._old_proxy_ip: str | None = None
        # Guards _backup_global_db_before_upgrade() against running twice: _upgrade_global_db_engine
        # is its only caller on a real run, but a direct invocation (tests, or a retry) calls it
        # again and only the first call should touch the filesystem.
        self._pre_upgrade_backup_done = False
        self._pre_upgrade_datadir_backup: dict | None = None
        self._pre_upgrade_volume_backup: dict | None = None
        # Taken from the still-running engine, immediately before it is stopped for the
        # pre-upgrade copy -- not after, when the copy itself runs cold against a datadir/volume
        # no query can reach any more.
        self._pre_upgrade_record: dict | None = None
        # Set only once the engine step actually stops the live container; None means the
        # rollback has nothing of this migration's to undo at the datadir level.
        self._engine_rollback_state: _EngineUpgradeRollbackState | None = None

    def bench_basic_backup(self, bench: MigrationBench):
        # `_service_rename_bench` reapplies this same rewrite later in `migrate_bench`, but
        # that is too late for a bench whose services tier was ALREADY renamed before this
        # bench arrived (restored from backup, added from another host, or migrated on its
        # own via the bench gate): the base backup below is the first thing to query the
        # database AND the first thing that may need to start a throwaway container for it,
        # and both still point at the pre-rename shape -- `db_host: global-db` resolves
        # nothing once the shared service is actually named `mariadb`, and the bench's own
        # compose still declares the OLD external network/volume names, which a `compose run`
        # (used when the bench is stopped) cannot attach to once the rename deleted them.
        # `_rewrite_bench_files` covers both in one call, writes only (never touches running
        # containers -- that is `_service_rename_bench`'s own job, gated on `bench.running`),
        # and is idempotent, so running it again from `_service_rename_bench` is a no-op.
        self._rewrite_bench_files(bench)
        super().bench_basic_backup(bench)

    def migrate_bench(self, bench: MigrationBench):
        self._admin_tools_and_config_bench(bench)
        self._service_rename_bench(bench)
        self._cap_container_logs(bench.path)
        self._apply_bench_compose_drift(bench)
        # Every RUNNING bench, not only one whose sites this run just discovered: a 0.20.0
        # compose carries `SITE_MAPPINGS: my-site.localhost`, a bare domain, and the 1.0.0 nginx
        # image reads that key as JSON. The old spelling parses to nothing, the rendered config
        # gets no `server { listen 80; }` at all, and the container comes up listening on no
        # port -- so the shared proxy answers 502 for a bench whose containers are all healthy
        # (measured on a real upgrade). Only `republish_site_map` re-derives that value from
        # `[sites]`; `_rewrite_bench_files` hand-patches the YAML and never touches it. Still
        # gated on `bench.running`, because this force-recreates nginx and must not start a
        # bench the operator stopped on purpose.
        if bench.running:
            self._republish_site_map(bench)
        else:
            # The checklist row still resolves (− nothing to do): the row exists because the
            # step exists; execution decides, the display reports.
            self._skip_step(self._republish_site_map)

    @step(
        area="benches",
        order=34,
        does="reconcile a bench's compose-file services against containers docker already created, after this migration's own rewrites",
    )
    def _apply_bench_compose_drift(self, bench: MigrationBench) -> None:
        """`_cap_container_logs` rewrites every bench compose LAST, after `_bump_admin_tools_adminer`
        and `_service_rename_bench` already reconciled whatever THEY each changed -- so a service
        that was up when the log cap landed drifts from its own file for good, the same hazard
        `_apply_services_compose_drift` closes for the shared services compose. Only a service
        that is RUNNING right now is named to `compose up`: naming a stopped one would start it,
        turning a bench (or one admin tool) back on for an operator who switched it off.
        """
        for compose_name in ("docker-compose.yml", "docker-compose.workers.yml", "docker-compose.admin-tools.yml"):
            compose_path = bench.path / compose_name
            if not compose_path.exists():
                continue
            running = self._running_services(compose_path)
            if not running:
                continue
            try:
                DockerClient(compose_file_path=compose_path, output=self.output).compose.up(
                    services=running, detach=True, pull="never", stream=False
                )
            except DockerException as e:
                self.output.warning(
                    f"{bench.name}: could not reconcile {compose_name} after this migration's rewrite "
                    f"({e}); some containers may still be on its old config "
                    f"(`docker compose -f {compose_path} up -d`)."
                )

    @step(
        area="benches",
        order=33,
        does="re-render the bench's nginx site map into the 1.0.0 JSON shape and recreate nginx",
    )
    def _republish_site_map(self, bench: MigrationBench) -> None:
        """Re-render nginx's `VIRTUAL_HOST`/`SITE_MAPPINGS` from `[sites]` and recreate the
        container, so the bench routes on the 1.0.0 image at all.

        Two failures ride on this. A 0.20.0 compose spells `SITE_MAPPINGS` as a bare domain; the
        1.0.0 nginx image reads it as JSON, parses nothing, renders no `listen` directive, and
        the container serves nothing while looking healthy. And a site `_write_sites_table` just
        discovered is recorded but unrouted. `_rewrite_bench_files` only hand-patches the compose
        YAML (renames, retags, network aliases) and never re-derives these two keys, which is the
        one thing `Bench.republish_site_map` does -- and no OTHER fm command re-renders compose
        on its own, so nothing else would ever fix either case.
        """
        from frappe_manager.services_manager.services import ServicesManager
        from frappe_manager.site_manager.site import Bench

        services_manager = ServicesManager(output_handler=self.output)
        services_manager.init()
        site_bench = Bench.get_object(
            bench.name, services_manager, benches_path=self.benches_dir, output_handler=self.output
        )
        site_bench.republish_site_map()

    def migrate_services(self):
        # This call sequence IS the checklist's row order: each step's declared `order` must
        # agree with its position here (pinned by test_services_checklist), because the live
        # checklist renders rows in declaration order and drives them in call order.
        # `_admin_tools_and_config_services` reaches `_upgrade_global_db_engine`, which takes
        # the pre-upgrade datadir/volume copy itself -- cold, right after its own engine stop
        # and before rewriting the image -- ahead of `_service_rename_services`'s own volume
        # copy (`_copy_data_volume`), which runs on the already-upgraded volume and holds no
        # pre-upgrade data by the time it copies.
        self._admin_tools_and_config_services()
        # Before the rename: that step ends in a `compose up`, which is what puts a changed
        # environment into the running proxy. Docker reads env once, at container creation, so a
        # write after it would sit on disk until some later, unrelated recreate.
        self._refresh_proxy_log_format()
        self._backfill_proxy_defaults()
        self._convert_proxy_vhostd_to_fragments()
        self._service_rename_services()
        self._add_postgres_service()
        self._tighten_secret_permissions()
        # After the rename: the networks it recreates are the ones being recorded.
        self._seed_network_config()
        self._warn_network_host_route_overlap()
        self._cap_container_logs(CLI_SERVICES_DIRECTORY)
        self._apply_services_compose_drift()

    @step(
        area="compose",
        order=12,
        does="apply the services compose rewrite so no container drifts from it",
    )
    def _apply_services_compose_drift(self):
        """`_cap_container_logs` just rewrote the services compose WITHOUT applying it: a service
        whose logging config changed now has config-hash drift against the container docker
        already created from the old file. Left alone, the next UNRELATED `compose up` anywhere
        on this host (a bench start, `fmx services start`, the entrypoint's own autostart check)
        silently recreates the shared database from that drift, with nobody waiting for the new
        container to actually answer -- a narrower version of the race this whole migration
        exists to close, measured recreating `fm_mariadb` mid `fmx migrate all` with "Global
        services started" already printed. Apply the drift here, under this migration's own wait,
        instead of leaving it to whichever command stumbles into it next.
        """
        compose_file_manager = self.services_manager.compose_file_manager
        if not compose_file_manager.exists():
            return

        with spinner(self.output, "Reconciling the global services after the log-cap rewrite"):  # type: ignore[arg-type]
            self._up_resolving_loaded_images(services=[], detach=True, stream=False)

        from frappe_manager.services_manager.services import ServicesManager

        services_manager = ServicesManager(output_handler=self.output)
        services_manager.init()
        services_manager.wait_for_database_services()

    @step(
        area="compose",
        order=11,
        does="cap container log size on every bench and the shared services",
    )
    def _cap_container_logs(self, directory: Path) -> None:
        """Docker's json-file driver never rotates, and a compose file written before 1.0.0 carries
        no `logging` block, so its containers grow on disk for the life of the container. A service
        that already declares one is left alone: that is either a newer write or an operator's own
        choice, and neither is ours to overwrite.
        """
        from frappe_manager.docker.compose_file import ComposeFile

        for compose_path in sorted(directory.glob("docker-compose*.yml")):
            try:
                doc = _load_yaml(compose_path.read_text())
            except Exception:
                continue
            changed = False
            for name, service in (doc.get("services") or {}).items():
                if not isinstance(service, MutableMapping) or service.get("logging"):
                    continue
                max_size, max_files = ComposeFile._log_limits(name)
                service["logging"] = {
                    "driver": "json-file",
                    "options": {"max-size": max_size, "max-file": str(max_files)},
                }
                changed = True
            if changed:
                compose_path.write_text(_dump_yaml(doc))
                self.logger.info(f"Capped container logs in {compose_path}")

    @step(
        area="proxy",
        order=4,
        does="bring the proxy's access-log format up to date",
    )
    def _refresh_proxy_log_format(self):
        """Bring an existing install's access-log format up to the one this fm ships.

        `generate_compose` applies onto the file already on disk and never re-renders from the
        template -- the same reason `_add_postgres_service` exists -- so the template decides what
        a NEW install gets and nothing else. The format is fm's own constant, which makes this a
        version-boundary change and therefore this tier's job, not a reconcile on some command's
        start path.
        """
        from frappe_manager import CLI_SERVICES_DIRECTORY
        from frappe_manager.site_manager.modules.nginx_logging import FM_JSON_LOG_FORMAT

        compose_path = CLI_SERVICES_DIRECTORY / "docker-compose.yml"
        if not compose_path.exists():
            return

        doc = _load_yaml(compose_path.read_text())
        services = doc.get("services")
        if not isinstance(services, dict):
            return

        # Either name: this runs before the rename, so a legacy install is still `global-nginx-proxy`.
        proxy = services.get("nginx-proxy") or services.get("global-nginx-proxy")
        if not isinstance(proxy, dict):
            return

        environment = proxy.get("environment")
        if not isinstance(environment, dict):
            return

        desired = FM_JSON_LOG_FORMAT.replace("$", "$$")
        if str(environment.get("LOG_FORMAT", "")) == desired:
            return

        environment["LOG_FORMAT"] = desired
        environment["LOG_FORMAT_ESCAPE"] = "json"
        compose_path.write_text(_dump_yaml(doc))
        self.output.info("Updated the global proxy's access-log format")

    @step(
        area="proxy",
        order=5,
        does="give the proxy the webroot mount and forwarded-proto default new installs get",
    )
    def _backfill_proxy_defaults(self) -> None:
        """Give an existing proxy the webroot mount and the forwarded-proto default a NEW install
        gets at create time.

        Same constraint as `_refresh_proxy_log_format`: `generate_compose` applies onto the file
        on disk and never re-renders, so neither would ever appear on an upgraded host. Without
        the webroot mount `ProxyStoragePaths` builds no `dirs.html` attribute at all, and
        `fm maintenance` and every external-domain HTTP-01 challenge die on an AttributeError.
        `TRUST_DOWNSTREAM_PROXY` unset means the image default, which passes a CLIENT-supplied
        `X-Forwarded-Proto` to gunicorn -- anyone may then assert https over plaintext.
        """
        from frappe_manager import CLI_SERVICES_DIRECTORY

        (CLI_SERVICES_DIRECTORY / "nginx-proxy" / "html").mkdir(parents=True, exist_ok=True)

        compose_path = CLI_SERVICES_DIRECTORY / "docker-compose.yml"
        if not compose_path.exists():
            return

        doc = _load_yaml(compose_path.read_text())
        services = doc.get("services")
        if not isinstance(services, dict):
            return
        proxy = services.get("nginx-proxy") or services.get("global-nginx-proxy")
        if not isinstance(proxy, dict):
            return

        changed = False

        mount = "./nginx-proxy/html:/usr/share/nginx/html"
        volumes = proxy.setdefault("volumes", [])
        if isinstance(volumes, list) and mount not in volumes:
            volumes.append(mount)
            changed = True

        environment = proxy.setdefault("environment", {})
        if isinstance(environment, dict) and "TRUST_DOWNSTREAM_PROXY" not in environment:
            environment["TRUST_DOWNSTREAM_PROXY"] = "false"
            changed = True

        if changed:
            compose_path.write_text(_dump_yaml(doc))
            self.output.info("Added the proxy's webroot mount and forwarded-proto default")

    @step(
        area="config",
        order=10,
        does="record the shared networks' subnet and the proxy's address in fmx's own config file",
    )
    def _seed_network_config(self) -> None:
        """Record the shared networks' subnet and the proxy's address in fm_config.

        A new install writes these at create; an upgraded one has an empty `[network]`, which
        leaves nothing able to recreate a network that gets deleted, and no pinned proxy address,
        so a proxy recreate can move the IP every bench's `extra_hosts` still names.
        """
        from frappe_manager.metadata_manager import FMConfigManager
        from frappe_manager.utils.network import detect_running_network, pick_proxy_ip

        # The executor's OWN instance, not a fresh read: it was loaded before this migration and
        # stamps the ledger through `export_to_toml` afterwards, which writes that document
        # wholesale. A seed written to disk here would be overwritten by the stamp.
        executor = getattr(self, "migration_executor", None)
        fm_config = getattr(executor, "fm_config_manager", None) or FMConfigManager.import_from_toml()
        changed = False

        for network_name, subnet_field in (
            ("fm-frontend-network", "subnet_cidr"),
            ("fm-backend-network", "backend_subnet_cidr"),
        ):
            if getattr(fm_config.network, subnet_field, None):
                continue
            running = detect_running_network(network_name)
            if not running:
                continue
            setattr(fm_config.network, subnet_field, running["subnet_cidr"])
            changed = True
            if network_name == "fm-frontend-network" and not fm_config.network.proxy_ip:
                # The proxy may be detached at this instant; a free address in the range it
                # already lives on beats persisting an empty one.
                fm_config.network.proxy_ip = running["proxy_ip"] or pick_proxy_ip(
                    running["subnet_cidr"], network_name
                )

        if changed:
            fm_config.export_to_toml()
            self.output.info(f"Recorded the shared network range {fm_config.network.subnet_cidr}")

    @step(
        area="config",
        # Shares `order` 10 with `_seed_network_config` on purpose: declaration ties resolve
        # in definition order (`declared_steps`), which puts this row after seed and BEFORE
        # the log-cap step -- matching the call sequence above, where the cap must stay
        # adjacent to the drift apply that reconciles its rewrite.
        order=10,
        does="warn when a shared network's subnet collides with one of the host's own routes",
    )
    def _warn_network_host_route_overlap(self) -> None:
        """A pre-1.0.0 install kept whatever subnet its shared network already had (see
        `_seed_network_config`'s own docstring); `find_available_subnet` only steers a NEW
        pick away from the host's own routes (`network.py`, e02132d2), so an existing network
        already sitting on one is never renumbered here -- the operator's containers are
        attached to it. This only reports the collision and names the by-hand fix.
        """
        from frappe_manager.utils.network import SUBNET_FIELD_BY_NETWORK, shared_network_host_route_overlaps

        for network_name, cidr in shared_network_host_route_overlaps().items():
            self.output.warning(
                f"{network_name} uses {cidr}, which this server's own network also uses, so "
                "sites may be unreachable. fmx won't change a live network. To fix: stop every "
                "bench and fmx's services, run `docker network rm "
                f"{network_name}`, delete `{SUBNET_FIELD_BY_NETWORK[network_name]}` under "
                "`[network]` in ~/frappe/fm_config.toml, then run any fmx command."
            )

    def _add_proxy_fmd_mount(self) -> bool:
        """Give an existing services compose the `fm.d` mount `ProxyDropins` fragments need.

        Same constraint as `_refresh_proxy_log_format` and `_add_postgres_service`:
        `generate_compose` applies onto the file already on disk and never re-renders from the
        template, so an existing install would otherwise never grow this mount and every
        fragment `ProxyDropins` writes would sit on the host with nothing inside the container
        to include it. Either service name: this runs before the rename, so a legacy install is
        still `global-nginx-proxy`. Returns whether the mount was added, because a new mount only
        reaches a RUNNING proxy on a container recreate: a reload re-reads config inside the
        container it already has, where `/etc/nginx/fm.d` does not exist yet, and a wildcard
        include of a missing directory is valid-and-inert, so every converted domain would
        silently lose its configuration with nothing failing anywhere.
        """
        from frappe_manager import CLI_SERVICES_DIRECTORY

        (CLI_SERVICES_DIRECTORY / "nginx-proxy" / "fmd").mkdir(parents=True, exist_ok=True)

        compose_path = CLI_SERVICES_DIRECTORY / "docker-compose.yml"
        if not compose_path.exists():
            return False

        doc = _load_yaml(compose_path.read_text())
        services = doc.get("services")
        if not isinstance(services, dict):
            return False

        proxy = services.get("nginx-proxy") or services.get("global-nginx-proxy")
        if not isinstance(proxy, dict):
            return False

        mount = "./nginx-proxy/fmd:/etc/nginx/fm.d"
        volumes = proxy.setdefault("volumes", [])
        if mount in volumes:
            return False

        volumes.append(mount)
        compose_path.write_text(_dump_yaml(doc))
        self.output.info("Added the fm.d fragment mount to the global proxy")
        return True

    @step(
        area="proxy",
        order=6,
        does="convert each domain's shared vhost.d file into ProxyDropins fragments",
    )
    def _convert_proxy_vhostd_to_fragments(self):
        """Add the `fm.d` mount, then convert every domain's shared `vhostd/<domain>` file from
        `# fm:<name> BEGIN/END` marked blocks (plus the legacy unmarked upload-limit directive
        and the pre-marker legacy https-redirect text) into `ProxyDropins` fragments.

        Per domain the write order is fixed and must not be reversed: each fragment is written
        FIRST, while the old marker/legacy text is still the only record of the setting, so a
        crash between writing a fragment and rewriting vhost.d just leaves the marker for a
        rerun to find and redo, idempotently. Only then does vhost.d get its one rewrite that
        strips the old markers/legacy text and prepends the `# fm:include` bootstrap. Doing it
        the other way -- or reloading per domain instead of once at the very end -- risks a
        moment where a marked `# fm:maintenance` block and its fragment are BOTH live, which
        duplicates `location = /fm-maintenance-page` and makes nginx refuse to start, taking
        every bench on the host down. One reload at the end, not per domain, is what keeps that
        window from ever reaching a running nginx.
        """
        from frappe_manager import CLI_SERVICES_DIRECTORY
        from frappe_manager.services_manager.proxy_dropins import ProxyDropins

        mount_added = self._add_proxy_fmd_mount()

        vhostd_dir = CLI_SERVICES_DIRECTORY / "nginx-proxy" / "vhostd"
        converted = False
        if vhostd_dir.exists():
            dropins = ProxyDropins.for_services_path(CLI_SERVICES_DIRECTORY)
            for vhost_file in sorted(p for p in vhostd_dir.iterdir() if p.is_file()):
                if self._convert_vhost_domain(dropins, vhost_file.name, vhost_file):
                    converted = True

        converted |= self._seed_proxy_fragments(ProxyDropins.for_services_path(CLI_SERVICES_DIRECTORY))

        if mount_added:
            self._recreate_proxy()
        elif converted:
            self._reload_proxy()

    def _seed_proxy_fragments(self, dropins) -> bool:
        """Write the three per-domain fragments a NEW 1.0.0 install gets, for every bench domain.

        The conversion above only rewrites what a legacy `vhostd/<domain>` already held, and a
        0.20.0 host held nothing for a plain bench: no `client_max_body_size` reached the proxy,
        so every upgraded bench kept nginx's built-in 1M default and refused uploads with a 413
        while its own config advertised 50M. `apply_upload_limit`/`apply_hsts`/`apply_proxy_retry`
        write these on create and on `fm start`, neither of which a migration runs.
        """
        from frappe_manager.services_manager.proxy_failover import upstream_retry_conf
        from frappe_manager.site_manager.modules.upload_limit import (
            domains_needing_upload_limit,
            upload_limit_conf,
        )
        from frappe_manager.ssl_manager.proxy_conf import hsts_conf

        changed = False
        benches_manager = getattr(self, "benches_manager", None)
        if benches_manager is None:
            return False

        for bench_name, compose_path in benches_manager.get_all_benches().items():
            config_path = compose_path.parent / "bench_config.toml"
            if not config_path.exists():
                continue
            try:
                doc = tomlkit.parse(config_path.read_text())
            except Exception:
                continue

            bench_limit = str(doc.get("upload_limit", "50M"))
            limits: dict[str, str] = {}
            for site_name, entry in (doc.get("sites") or {}).items():
                domains = [str(site_name)]
                if hasattr(entry, "get"):
                    domains += [str(alias) for alias in (entry.get("alias_domains") or [])]
                    site_limit = str(entry.get("upload_limit") or bench_limit)
                else:
                    site_limit = bench_limit
                for domain in domains:
                    limits[domain] = site_limit
            if not limits:
                limits = {bench_name: bench_limit}

            for domain in sorted(limits):
                for name, content in (
                    ("upstream-retry", upstream_retry_conf()),
                    ("hsts", hsts_conf("off")),
                ):
                    changed |= bool(dropins.set(domain, name, content))
            for domain in domains_needing_upload_limit(sorted(limits)):
                changed |= bool(dropins.set(domain, "upload-limit", upload_limit_conf(limits[domain])))

        if changed:
            self.output.info("Wrote the proxy's per-domain upload limit, retry and HSTS fragments")
        return changed

    def _convert_vhost_domain(self, dropins, domain: str, vhost_file: Path) -> bool:
        """Convert one domain's vhost.d file; returns whether it held anything to convert.

        The maintenance fragment carries the old block's BODY verbatim (markers excluded): it
        already holds the bypass token and allow-lists, which this migration has no business
        re-rendering. https-redirect and hsts are re-rendered from their current content
        functions instead, since their old bodies carry no per-domain data beyond, for hsts, the
        STS value extracted below.
        """
        from frappe_manager.services_manager.proxy_dropins import INCLUDE_BEGIN, INCLUDE_END
        from frappe_manager.site_manager.modules.upload_limit import upload_limit_conf
        from frappe_manager.ssl_manager.proxy_conf import hsts_conf, https_redirect_conf

        maintenance_re = re.compile(
            r"^# fm:maintenance BEGIN.*?\n(.*?)^# fm:maintenance END\n?", re.DOTALL | re.MULTILINE
        )
        https_redirect_re = re.compile(
            r"^# fm:https-redirect BEGIN.*?^# fm:https-redirect END\n?", re.DOTALL | re.MULTILINE
        )
        hsts_re = re.compile(r"^# fm:hsts BEGIN.*?\n(.*?)^# fm:hsts END\n?", re.DOTALL | re.MULTILINE)
        hsts_value_re = re.compile(r'    set \$fm_hsts_value "([^"]*)";')
        upload_limit_re = re.compile(r"client_max_body_size\s+([^;]+);\n?")
        bootstrap_re = re.compile(re.escape(INCLUDE_BEGIN) + r".*?" + re.escape(INCLUDE_END) + r"\n?", re.DOTALL)

        text = vhost_file.read_text()
        fragments: dict[str, str] = {}

        match = maintenance_re.search(text)
        if match:
            fragments["maintenance"] = match.group(1)
            text = maintenance_re.sub("", text, count=1)

        if https_redirect_re.search(text):
            fragments["https-redirect"] = https_redirect_conf()
            text = https_redirect_re.sub("", text, count=1)
        elif _LEGACY_RE.search(text):
            fragments["https-redirect"] = https_redirect_conf()
            text = _LEGACY_RE.sub("", text, count=1)

        match = hsts_re.search(text)
        if match:
            value_match = hsts_value_re.search(match.group(1))
            fragments["hsts"] = hsts_conf(value_match.group(1) if value_match else "off")
            text = hsts_re.sub("", text, count=1)

        match = upload_limit_re.search(text)
        if match:
            fragments["upload-limit"] = upload_limit_conf(match.group(1).strip())
            text = upload_limit_re.sub("", text, count=1)

        if not fragments:
            return False

        self.backup_manager.backup(vhost_file)

        for name, content in fragments.items():
            dropins.set(domain, name, content)

        # `text` is this file's remainder with the old markers stripped -- but NOT with an
        # include block stripped, and the file may well have carried one already: `fmx
        # maintenance` is whitelisted past the migration gate and writes one, and a retried
        # migration finds the one `dropins.set()` above wrote on its first pass. Pairing the
        # bootstrap read back from disk with a `text` that still holds its own emitted the same
        # include TWICE, which makes nginx refuse the whole config ("directive is duplicate")
        # and every later reload fail -- measured on a real host as 503 for every site. One
        # block by construction: strip every block out of the remainder, prepend exactly one.
        current = vhost_file.read_text()
        bootstrap_match = bootstrap_re.search(current)
        bootstrap = bootstrap_match.group(0) if bootstrap_match else ""
        vhost_file.write_text(bootstrap + bootstrap_re.sub("", text))
        return True

    def _reload_proxy(self):
        """Reload whichever proxy service name is currently running.

        This runs before `_service_rename_services`, so a legacy install may still be
        `global-nginx-proxy`; a stopped proxy (nothing running under either name) has nothing to
        reload and the converted fragments simply apply the next time it starts.
        """
        from frappe_manager.ssl_manager.nginx_controller import NginxController

        docker_client = self.services_manager.docker
        for service_name in ("nginx-proxy", "global-nginx-proxy"):
            if docker_client.compose.is_service_running(service_name):
                NginxController(
                    service_name, self.services_manager.compose_file_manager, docker_client, self.output
                ).reload()
                return

    def _recreate_proxy(self):
        """Recreate the proxy so a newly added mount is actually in the container.

        Docker binds mounts at container creation, so the fragments are invisible to a running
        proxy until it is recreated; a stopped proxy picks them up when it next starts. This
        drops every bench on the host for the moment the container restarts, which is the price
        of the mount and is why it happens once, here, rather than on some command's start path.
        """
        docker_client = self.services_manager.docker
        for service_name in ("nginx-proxy", "global-nginx-proxy"):
            if docker_client.compose.is_service_running(service_name):
                self.output.change_head("Recreating the global proxy for the fm.d mount")
                docker_client.compose.up(
                    services=[service_name],
                    force_recreate=True,
                    pull="never",
                    stream=False,
                    exec_timeout=COMPOSE_RECREATE_EXEC_TIMEOUT_SECONDS,
                )
                self.output.effect("Recreated the global proxy")
                return

    @step(
        area="compose",
        order=9,
        does="add the postgres service to the services compose, switched off",
    )
    def _add_postgres_service(self):
        """Give an existing services compose the `postgres` service, switched off.

        `ServicesManager.generate_compose` applies env, labels and users onto the file already on
        disk; it never re-renders from the template. That is deliberate -- it is what preserves a
        pinned subnet, a proxy IP and any profile fm set earlier -- and it means a host created
        before this service existed would never grow one, and `fm create --db-type postgres`
        against fm's own server would fail with "no such service".

        Carried in the `disabled` profile, so adding it starts nothing: the reconciler switches it
        on the first time a site actually lives on it.
        """
        from frappe_manager import CLI_SERVICES_DIRECTORY
        from frappe_manager.utils.helpers import get_template_path, random_password_generate

        compose_path = CLI_SERVICES_DIRECTORY / "docker-compose.yml"
        if not compose_path.exists():
            return

        doc = _load_yaml(compose_path.read_text())
        services = doc.get("services")
        if not isinstance(services, dict) or "postgres" in services:
            return

        template_name = (
            "docker-compose.services.osx.tmpl"
            if platform.system() == "Darwin"
            else "docker-compose.services.tmpl"
        )
        template = _load_yaml(get_template_path(template_name).read_text())
        service = template["services"]["postgres"]
        # The image is a placeholder too, and on exactly the same footing as the USER one below:
        # `{{ images.postgres }}` is substituted by `generate_compose`, which this path does not
        # run, so copying the service verbatim left docker refusing the literal braces with
        # "invalid reference format" -- the first time an operator ever switched postgres on,
        # long after the migration that wrote it.
        service["image"] = upstream_images()["postgres"]
        # The template carries USER placeholders that only `ServicesManager.generate_compose`
        # substitutes, and it is not on this path: copying the service verbatim left
        # `user: REPLACE_WITH_CURRENT_USER`, which docker rejects with "no matching entries in
        # passwd file" the first time the container is started. Darwin drops the key entirely,
        # the same call `create` makes there.
        if platform.system() == "Darwin":
            service.pop("user", None)
        else:
            service["user"] = f"{os.getuid()}:{os.getgid()}"
            # The bind-mount SOURCE has to exist before compose starts the container, or docker
            # creates it root-owned and postgres cannot write its datadir into it -- the same
            # rule the admin-tools plugin mount follows (bench_admin_tools.py:248).
            (CLI_SERVICES_DIRECTORY / "postgres" / "data").mkdir(parents=True, exist_ok=True)
        services["postgres"] = service

        secret_path = CLI_SERVICES_DIRECTORY / "secrets" / "postgres_root_password.txt"
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        if not secret_path.exists():
            write_text_atomic(
                secret_path, random_password_generate(password_length=24, symbols=False), mode=0o600
            )
        doc.setdefault("secrets", {})["postgres_root_password"] = {"file": str(secret_path.absolute())}

        if "volumes" in template and platform.system() == "Darwin":
            doc.setdefault("volumes", {})["postgres-data"] = template["volumes"]["postgres-data"]

        compose_path.write_text(_dump_yaml(doc))
        self.output.effect("Added the postgres service to the global services (switched off)")

    @step(
        area="compose",
        order=9,
        does="make the stored database passwords readable only by their owner",
    )
    def _tighten_secret_permissions(self):
        """Take group and world off the secrets an older install left at the umask default.

        These files hold the MariaDB and Postgres ROOT passwords. They were written with
        `write_text`, so they carry whatever the umask gave them -- measured at 0664 on a real
        install, group-WRITABLE as well as world-readable, inside a 0775 directory. Any other
        account on a shared host could read them, and a migration is the only moment fmx touches
        that directory on a host it did not just create.

        Its own step rather than part of the postgres one: that returns early on a host that
        already has postgres, which is exactly the long-lived install most likely to be carrying
        loose permissions. Compose reads these as the invoking user, so nothing in a container
        notices.
        """
        secrets_dir = CLI_SERVICES_DIRECTORY / "secrets"
        if not secrets_dir.is_dir():
            return

        loosened = [p for p in secrets_dir.glob("*.txt") if p.stat().st_mode & 0o077]
        if not loosened and not (secrets_dir.stat().st_mode & 0o077):
            return

        self.output.change_head("Restricting the stored database passwords")
        secrets_dir.chmod(0o700)
        for path in loosened:
            path.chmod(0o600)
        self.output.effect(
            f"Restricted {len(loosened)} stored database password(s) to this user only"
        )

    def undo_services_migrate(self):
        # The rename ran last, so its FILE-level rollback must undo first -- but starting
        # anything has to wait: `_undo_service_rename_services` only restores the compose file
        # and networks now, `_undo_admin_tools_and_config_services` runs the engine datadir
        # rollback (if this run's engine step touched it) on top of that, and only once the
        # datadir is back in a shape the old engine can read does `_start_restored_global_stack`
        # try to bring anything up. Starting first and rolling the datadir back after -- what
        # this used to do -- means the old engine's very first start is against the still-
        # upgraded files, which it refuses, and nothing ever retries the start once the datadir
        # rollback finishes.
        # A rollback restarts benches against the RESTORED (pre-upgrade) composes, which name
        # the old images, not the ones this run just re-tagged -- so the re-tag flag from the
        # forward pass must not survive into it. Left True, `_start_bench` below would pull
        # v1.0.0 images for a bench about to run its v0.20.0 compose: wasted bandwidth on every
        # rollback, pinned here rather than at the flag's own forward-pass site because THIS is
        # the boundary between what the forward run touched and what the undo is allowed to see.
        self._images_retagged = False
        # Captured BEFORE the engine datadir rollback below, which clears
        # `_engine_rollback_state` in its own `finally` once it has run: this is the one chance
        # to see whether the engine step stopped the live container before that evidence is gone.
        engine_was_stopped = self._engine_rollback_state is not None
        # A refusal that never reached the rename's own teardown loop (the global-db pre-upgrade
        # disk gate, the pullable-images preflight, or anything earlier still) has nothing of
        # the rename's to undo -- every bench and the global stack are exactly as this run found
        # them. Tearing them down here anyway, and then reaching `_start_restored_global_stack`
        # with `_was_running` empty (only the rename's own loop ever populates it), is what
        # turns a refusal into the outage a halt is supposed to be the only way to get.
        # `getattr`, like the engine-state check above's siblings elsewhere in this class: a
        # direct call into this method (a test, a retry) predating this flag has nothing to
        # undo of the rename's either.
        rename_started = getattr(self, "_rename_started", False)
        if rename_started:
            self._undo_service_rename_services()
        # A ladder that exhausted every rung still raises -- correctly, nothing left to try --
        # but the stack restart below is independent unwinding, not a retry of the engine
        # rollback: skipping it over an engine failure is what used to leave a halted engine,
        # every bench still down and the proxy unreloaded on top of the one thing already
        # irrecoverable without manual help. `TerminalRollbackFailure` is deferred and combined
        # rather than displayed here, so neither failure hides the other and the operator still
        # reads the ladder's own message LAST, after this method's remaining work is done.
        pending_failure: TerminalRollbackFailure | None = None
        try:
            self._undo_admin_tools_and_config_services()
        except TerminalRollbackFailure as e:
            pending_failure = e
        if rename_started or engine_was_stopped:
            try:
                self._start_restored_global_stack()
            except TerminalRollbackFailure as e:
                pending_failure = pending_failure.combine(e) if pending_failure is not None else e
        if pending_failure is not None:
            raise pending_failure

    def undo_bench_migrate(self, bench: MigrationBench):
        compose_path = bench.path / "docker-compose.admin-tools.yml"

        for backup in self.backup_manager.backups:
            if backup.src == compose_path:
                self._restore_and_track(backup, f"admin tools compose for {bench.name}")
                break

        # Only the FILE this migration placed, never the directory: docker resolves that
        # directory to an inode when the adminer container starts (docker-compose.admin-tools.tmpl)
        # and keeps that inode for the container's whole life, so rmtree-ing it while a container
        # is still running strands the inode and silently drops the login plugin. The directory
        # itself belongs to `BenchAdminTools`, not this migration step.
        adminer_plugin = bench.path / "configs" / "adminer" / "000-fm-login.php"
        adminer_plugin.unlink(missing_ok=True)

        # The flow-server program shares the frappe container's own conf (`web.*`), so deleting
        # that file would take gunicorn's program with it and bring the bench back with no web
        # process at all. bench_config.toml and common_site_config.json are already restored by
        # the generic per-bench backup loop above, so re-rendering from them puts the split confs
        # back the way they were, flow program included or not.
        self._rerender_bench_supervisor(bench)

    def _rerender_bench_supervisor(self, bench: MigrationBench) -> None:
        """Re-render a bench's split supervisor confs from whatever `bench_config.toml` currently
        says, best effort: the caller is a rollback, and a bench whose config will not load is
        already being told so by the step that failed."""
        from frappe_manager.site_manager.bench_config import BenchConfig
        from frappe_manager.site_manager.modules.bench_supervisor import BenchSupervisor

        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return
        try:
            bc = BenchConfig.import_from_toml(config_path)
            BenchSupervisor(None, bc, bench.name, output_handler=self.output).setup_supervisor(bench.path, force=True)
        except Exception as e:
            self.output.warning(
                f"{bench.name}: could not re-render the supervisor config ({e}); "
                f"run 'fmx update {bench.name} --reconfigure-supervisor' by hand."
            )

    @step(
        area="benches",
        # `in_plan=False`: this declaration GROUPS the member steps `_place_realip_conf`
        # through `_bump_admin_tools_adminer` (plan orders 13-31) into the bench checklist's
        # one "admin tools and config" row; the plan already lists the members one by one, so
        # a plan row here would count the same work twice. `order` is inert for it.
        order=13,
        does="bring the bench's admin tools and config files up to the 1.0.0 shape",
        in_plan=False,
    )
    def _admin_tools_and_config_bench(self, bench: MigrationBench):
        # Bench nginx config applies to every bench, before the admin-tools
        # early returns below.
        self._place_realip_conf(bench)
        # Before the refresh below: that step unconditionally deletes `conf.d/default.conf` to
        # force a re-render on nginx's NEXT start, which says nothing about what this bench's
        # nginx is actually serving right now -- and that current state is what this step has to
        # match.
        self._migrate_upload_limit_layout(bench)
        self._refresh_nginx_default_conf(bench)
        self._add_nginx_depends_on(bench)
        self._add_fm_sockets_volume(bench)
        self._move_admin_tools_credentials(bench)
        # Ahead of the key drop: this one renames keys the drop list may later be told to remove.
        self._rewrite_ssl_table(bench)
        # After the ssl rewrite: certificates and DNS-01 credential sets must already be at
        # their [ssl] home for this to find them.
        self._normalize_enum_repr_values(bench)
        # Also ahead of it, and for the same reason: this moves `[database]` rather than dropping
        # it, so it has to run while the table is still there.
        self._write_sites_table(bench)
        # Immediately after it, and before anything else reads `[sites]`: an earlier revision of
        # the step above left an entry for a site that never existed, and every step below resolves
        # a primary site out of this table.
        self._drop_phantom_sites(bench)
        # After the phantoms are gone: this gives EVERY entry a table, so a phantom run through it
        # first would stop looking empty and survive for good.
        self._write_database_records(bench)
        # Before the backups reshape below: a tag-era file gets its keys renamed first, so a
        # config carrying BOTH old shapes leaves this method fully current.
        self._rename_deploy_tag_keys(bench)
        # After the sites table exists: each history row's single dump has to be filed under a
        # SITE, and the primary is the only site a pre-0.20 bench ever dumped.
        self._rewrite_deploy_history(bench)
        # Right after the two steps above, and before anything below: both still manipulate the
        # OLD flat `[deploy_state]` shape (tag-era keys; the single `backup` string), so the
        # reshape has to see a config already normalized to `current_image`/`previous_image`/
        # `image`/`backups` before it turns those flat keys into `Deployment` records.
        self._reshape_deploy_state_to_deployments(bench)
        self._rewrite_switch_migrate(bench)
        self._rewrite_switch_maintenance(bench)
        # Last of the config rewrites: it resolves through `resolve_primary_site`, so the sites
        # table it reads has to be written already.
        self._backfill_default_site(bench)
        self._drop_removed_config_keys(bench)
        # Last: renames the ledger table itself, ahead of the bench version stamp the executor
        # writes after `migrate_bench` returns, which only mutates an existing [schema] table.
        self._rename_schema_table(bench)
        # After every other config rewrite: this constructs a real BenchConfig off the file to
        # re-render supervisor, which would choke on a table this method's earlier steps have
        # not yet brought current (e.g. a still-[migration_state] bench).
        self._configure_flow_server(bench)

        self._bump_admin_tools_adminer(bench)

    @step(
        area="benches",
        order=31,
        does="bump the admin-tools Adminer image to 5 with the login plugin",
    )
    def _bump_admin_tools_adminer(self, bench: MigrationBench):
        compose_path = bench.path / "docker-compose.admin-tools.yml"
        if not compose_path.exists():
            return

        yaml = YAML()
        yaml.preserve_quotes = True
        compose_data = yaml.load(compose_path.read_text())

        adminer = (compose_data.get("services") or {}).get("adminer")
        if adminer is None:
            return

        before = (adminer.get("image"), list(adminer.get("volumes") or []), dict(adminer.get("environment") or {}))

        adminer["image"] = "adminer:5"

        environment = adminer.get("environment")
        if environment is not None:
            environment.pop("ADMINER_DEFAULT_SERVER", None)
            if not environment:
                del adminer["environment"]

        adminer["volumes"] = ADMINER_VOLUMES

        after = (adminer.get("image"), list(adminer.get("volumes") or []), dict(adminer.get("environment") or {}))
        if before == after:
            return

        self.backup_manager.backup(compose_path, bench_name=bench.name)
        compose_data["x-version"] = str(self.version)

        with compose_path.open("w") as f:
            yaml.dump(compose_data, f)

        self._heal_adminer_mount(bench, compose_path)
        self.output.effect(f"Updated admin tools (Adminer 5 + login plugin) for {bench.name}")

    @step(
        area="benches",
        order=16,
        does="order bench nginx after the frappe and socketio services it depends on",
    )
    def _add_nginx_depends_on(self, bench: MigrationBench):
        """Order bench nginx after the two services it names as upstreams.

        nginx resolves `frappe-site` and `socketio-site` at config parse and aborts with
        `[emerg] host not found in upstream` if either is missing, so whichever container wins
        the startup race dies -- and a dev bench's `restart: no` leaves it dead, taking the whole
        create down with it. `service_started` is the condition, not `service_healthy`: the alias
        is registered when the container starts, and nginx needs the NAME, not a ready app.

        Compose files are generated once at create, so the template carries this for new benches
        and existing ones are healed here.
        """
        compose_path = bench.path / "docker-compose.yml"
        if not compose_path.exists():
            return

        yaml = YAML()
        yaml.preserve_quotes = True
        compose_data = yaml.load(compose_path.read_text())
        services = (compose_data or {}).get("services") or {}
        nginx = services.get("nginx")
        if not isinstance(nginx, dict) or "depends_on" in nginx:
            return

        wanted = [name for name in ("frappe", "socketio") if name in services]
        if not wanted:
            return

        self.backup_manager.backup(compose_path, bench_name=bench.name)
        nginx["depends_on"] = wanted
        with compose_path.open("w") as f:
            yaml.dump(compose_data, f)
        self.output.info(f"Ordered nginx after {', '.join(wanted)} for {bench.name}")

    @step(
        area="benches",
        order=17,
        does="add the shared socket volumes to benches that predate them",
    )
    def _add_fm_sockets_volume(self, bench: MigrationBench):
        """A bench created before 0.19.0.dev0 never gained the shared `/fm-sockets` volume, so
        the workers compose's `external: true` reference to it (docker-compose.workers.tmpl)
        fails with "could not be found" and no container shares its socket directory with another.

        `fm-flow` is the same shape for a different socket: frappe hard-codes the flow daemon's
        runtime directory to `<bench>/flow-server`, inside the bind-mounted workspace, and on
        macOS that mount is virtiofs -- where the daemon's chmod of its own socket fails and it
        crash-loops. A volume over that one subpath is a real filesystem while everything around
        it stays bind-mounted and editable. Shared rather than per-container because flow is
        reached from doctype code, which also runs in a worker.

        The workers file is left alone: `BenchWorkers.generate_compose` re-renders it whole, with
        the same prefix, on every worker sync.
        """
        compose_path = bench.path / "docker-compose.yml"
        if not compose_path.exists():
            return

        yaml = YAML()
        yaml.preserve_quotes = True
        compose_data = yaml.load(compose_path.read_text())
        services = (compose_data or {}).get("services") or {}
        if not services:
            return

        prefix = f"{get_container_name_prefix(bench.name)}{CLI_DEFAULT_DELIMETER}"
        volumes = compose_data.get("volumes")
        if volumes is None:
            volumes = {}
            compose_data["volumes"] = volumes

        # socketio is node and never reaches the flow daemon, so it keeps only the supervisor
        # socket; everything running frappe's own python gets both.
        wanted = (
            ("fm-sockets", "fm-sockets:/fm-sockets", ("frappe", "socketio", "schedule")),
            ("fm-flow", "fm-flow:/workspace/frappe-bench/flow-server", ("frappe", "schedule")),
        )

        pending = []
        for key, mount, targets in wanted:
            existing = volumes.get(key)
            volume_name = f"{prefix}{key}"
            has_volume = isinstance(existing, dict) and existing.get("name") == volume_name
            missing_mounts = [
                name for name in targets if name in services and mount not in (services[name].get("volumes") or [])
            ]
            if not has_volume or missing_mounts:
                pending.append((key, mount, volume_name, existing, missing_mounts))

        if not pending:
            return

        self.backup_manager.backup(compose_path, bench_name=bench.name)

        for key, mount, volume_name, existing, missing_mounts in pending:
            if existing is None:
                entry = {"name": volume_name}
                if hasattr(volumes, "insert"):
                    volumes.insert(0, key, entry)
                else:
                    volumes[key] = entry
            else:
                existing["name"] = volume_name
            for name in missing_mounts:
                services[name].setdefault("volumes", []).insert(0, mount)

        with compose_path.open("w") as f:
            yaml.dump(compose_data, f)
        self.output.info(f"Added the shared socket volumes to {bench.name}'s compose")

    def _heal_adminer_mount(self, bench: MigrationBench, compose_path: Path) -> None:
        """Place the login plugin, and recreate the container if that just recreated its directory.

        Only when THIS call had to recreate the directory, and only while the tools it feeds are
        actually turned on: docker resolves the bind mount to an inode at container start (see
        docker-compose.admin-tools.tmpl), so a directory that came back from nothing under a
        container that is still running the OLD inode leaves the login plugin invisible to it --
        the exact gap `undo_bench_migrate` used to leave open by rmtree-ing this directory out from
        under a running container. Recreating unconditionally would instead bounce a healthy
        adminer on every dev-build rerun, since 1.0.0.dev0 sorts below 1.0.0.
        """
        if self._place_adminer_plugin(bench) and self._admin_tools_enabled(bench):
            self._recreate_adminer_container(bench, compose_path)

    def _place_adminer_plugin(self, bench: MigrationBench) -> bool:
        """Write the login plugin, and report whether its directory had to be created fresh.

        That directory is a bind-mount SOURCE (docker-compose.admin-tools.tmpl): docker resolves
        it to an inode once, when the adminer container starts, and keeps that inode for the
        container's whole life. Reporting "created fresh" is what lets `migrate_bench` tell a
        directory that was already there -- whatever container is running still has the right
        inode -- from one that just came back from nothing, which a running container has to be
        told about or it keeps serving the vanished one and the login plugin silently disappears.
        """
        adminer_config_dir = bench.path / "configs" / "adminer"
        created = not adminer_config_dir.exists()
        adminer_config_dir.mkdir(parents=True, exist_ok=True)
        plugin_template = get_template_path("adminer/000-fm-login.php")
        (adminer_config_dir / "000-fm-login.php").write_bytes(plugin_template.read_bytes())
        return created

    def _admin_tools_enabled(self, bench: MigrationBench) -> bool:
        """Raw TOML, like the other per-bench reads here: a migration runs against whatever is on
        disk, which `BenchConfig` may not parse yet."""
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return False
        try:
            return bool(tomlkit.parse(config_path.read_text()).get("admin_tools", False))
        except Exception:
            return False

    def _recreate_adminer_container(self, bench: MigrationBench, compose_path: Path) -> None:
        """Re-resolve the adminer bind mount after its source directory came back from nothing.

        `force_recreate` is the same lever `BenchAdminTools.enable(force_recreate_container=True)`
        pulls for this exact reason (site.py, bench_orchestrator.py, update.py); only `adminer` is
        named because mailpit does not bind-mount this directory and has nothing stale to
        re-resolve. Best-effort: a schema migration failing outright because docker happened to be
        unreachable during this heal would roll back changes that have nothing to do with the
        container, which is worse than leaving the mount stale for the operator to restart by hand.
        """
        try:
            DockerClient(compose_file_path=compose_path, output=self.output).compose.up(
                services=["adminer"],
                detach=True,
                pull="never",
                force_recreate=True,
            )
        except DockerException as e:
            self.output.warning(
                f"Recreated the adminer plugin directory for {bench.name} but could not recreate "
                f"its container ({e}); its login cards will stay stale until it is restarted "
                f"(`docker compose -f {compose_path} up -d --force-recreate adminer`)."
            )

    def _running_services(self, compose_path: Path) -> list[str]:
        """Service names from `compose_path` that are up right now -- read live from docker, since
        admin tools (and a bench's main containers) can be running or not independent of
        anything this migration has written to disk yet.

        `get_all_services_status` asks `docker compose ps`, which docker scopes by PROJECT (the
        bench directory), not by the `-f` file passed in: a bench's three compose files share one
        project, so every one of them sees the SAME answer -- the union of services across all
        three. Naming that union to a single file's `up` fails outright with `no such service`
        for whatever the OTHER two files own. `declared_services` (`config --services`) IS scoped
        to this file, so intersecting it with the union is what recovers "running, and actually
        in this file" -- iterated in the file's own declaration order so a caller's `up` gets a
        deterministic list rather than one whose order depends on set-iteration internals.
        """
        try:
            compose = DockerClient(compose_file_path=compose_path, output=self.output).compose
            running = {status.get("Service") for status in compose.get_all_services_status() if status.get("State") == "running"}
            declared = compose.declared_services()
        except DockerException:
            return []
        return [service for service in declared if service in running]

    @step(
        area="benches",
        order=13,
        does="write the bench's nginx real-IP config",
    )
    def _place_realip_conf(self, bench: MigrationBench):
        from frappe_manager import CLI_SERVICES_DIRECTORY
        from frappe_manager.site_manager.modules.realip import build_bench_realip_conf

        subnet = None
        try:
            yaml = YAML()
            data = yaml.load((CLI_SERVICES_DIRECTORY / "docker-compose.yml").read_text())
            # Either spelling: the per-bench tier always runs AFTER `migrate_services` renamed
            # this key, so reading only the legacy name can never hit and the step would depend
            # entirely on the daemon fallback below, which writes nothing while the proxy is down.
            networks = data.get("networks") or {}
            ipam = ((networks.get("frontend-network") or networks.get("global-frontend-network")) or {}).get(
                "ipam"
            ) or {}
            subnet = (ipam.get("config") or [{}])[0].get("subnet")
        except Exception:
            subnet = None
        if not subnet:
            try:
                from frappe_manager.utils.network import detect_running_network

                info = detect_running_network()
                subnet = info.get("subnet_cidr") if info else None
            except Exception:
                subnet = None
        if not subnet:
            return
        conf_dir = bench.path / "configs" / "nginx" / "conf" / "custom"
        conf_dir.mkdir(parents=True, exist_ok=True)
        (conf_dir / "real-ip.conf").write_text(build_bench_realip_conf(str(subnet)))
        self.output.info(f"Placed bench nginx real-ip conf for {bench.name}")

    @step(
        area="benches",
        order=14,
        does="move the upload-size limit to the per-site nginx conf layout",
    )
    def _migrate_upload_limit_layout(self, bench: MigrationBench) -> None:
        """Move `client_max_body_size` from the flat `custom/upload-limit.conf` to one file per
        site once this bench's nginx conf can serve them, mirroring `Bench.ensure_fm_nginx_confs()`
        / `nginx_conf_serves_per_site()` (site.py) -- the same probe `fm auth` already needed for
        per-site `auth_basic`, for the same reason: `custom/*.conf` is included in every site's
        server block, a second `client_max_body_size` in one context is fatal even across two
        `include`d files, so the flat file and the per-site files can never both exist.

        Read BEFORE `_refresh_nginx_default_conf` deletes `conf.d/default.conf`: that deletion
        forces a re-render on nginx's NEXT start and says nothing about what is being served right
        now, which is what this step has to match. Forcing a per-site layout onto a conf that does
        not `include` per-site directories would serve every site from a directory nginx never
        reads -- i.e. with no limit enforced at all.

        The removal of the unwanted representation and the write of the wanted one happen in this
        one pass, with no reload in between either side: this tier never reloads bench nginx (see
        `_refresh_nginx_default_conf`), so a currently running nginx keeps serving whatever it
        already loaded until its next real start, when the freshly rendered conf and these files
        agree with each other.
        """
        from frappe_manager.site_manager.modules.upload_limit import upload_limit_conf

        conf_dir = bench.path / "configs" / "nginx" / "conf"
        default_conf = conf_dir / "conf.d" / "default.conf"
        per_site = default_conf.is_file() and bool(_PER_SITE_CUSTOM_INCLUDE_RE.search(default_conf.read_text()))

        bench_limit = "50M"
        site_limits: dict[str, str] = {}
        config_path = bench.path / "bench_config.toml"
        if config_path.exists():
            try:
                doc = tomlkit.parse(config_path.read_text())
            except Exception:
                doc = {}
            bench_limit = str(doc.get("upload_limit", bench_limit))
            for name, entry in (doc.get("sites") or {}).items():
                value = entry.get("upload_limit") if hasattr(entry, "get") else None
                if value:
                    site_limits[str(name)] = str(value)

        custom_dir = conf_dir / "custom"
        flat_path = custom_dir / "upload-limit.conf"
        # Every site on DISK, not just the recorded ones: this runs before `_write_sites_table`,
        # so on a pre-1.0.0 bench `site_names` still falls back to the bench's own name and a
        # second site would get no per-site conf at all on the one migration that writes them.
        on_disk = read_sites_on_disk(bench.path)
        every_site = list(dict.fromkeys([*bench.site_names, *on_disk]))
        per_site_paths = {site: custom_dir / site / "upload-limit.conf" for site in every_site}

        wanted: dict[Path, str] = {}
        if per_site:
            for site, path in per_site_paths.items():
                wanted[path] = upload_limit_conf(site_limits.get(site, bench_limit))
        else:
            wanted[flat_path] = upload_limit_conf(bench_limit)

        changed = False
        # Sweep whichever representation is not wanted -- only when it is fm's own shape, so an
        # operator's hand-edited conf under the same name is left alone.
        for path in [flat_path, *per_site_paths.values()]:
            if path in wanted or not path.exists():
                continue
            if not _UPLOAD_LIMIT_CONF_RE.match(path.read_text()):
                continue
            self.backup_manager.backup(path, bench_name=bench.name)
            path.unlink()
            changed = True

        for path, content in wanted.items():
            if path.exists() and path.read_text() == content:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            changed = True

        if not per_site and site_limits:
            self.output.warning(
                f"Per-site upload limits on {', '.join(sorted(site_limits))} are recorded but not "
                f"enforced yet: {bench.name}'s nginx conf predates one server block per site, so "
                "the whole bench follows its bench-wide upload_limit. Run 'fmx migrate' to re-render "
                "the conf and apply it."
            )

        if changed:
            self.output.info(
                f"Moved {bench.name}'s nginx upload limit to the "
                f"{'per-site' if per_site else 'flat'} conf layout"
            )

    @step(
        area="benches",
        order=15,
        does="drop the generated nginx default.conf so it re-renders with the JSON access log",
    )
    def _refresh_nginx_default_conf(self, bench: MigrationBench):
        """Drop the generated default.conf so the entrypoint re-renders it from
        the new image template (JSON access log). Regenerating it is routine in
        fm (see bench_orchestrator), and every host-side addition lives in
        conf.d/ or custom/ instead of in this file."""
        default_conf = bench.path / "configs" / "nginx" / "conf" / "conf.d" / "default.conf"
        if not default_conf.exists():
            return
        self.backup_manager.backup(default_conf, bench_name=bench.name)
        default_conf.unlink()

        # Only the ENTRYPOINT re-renders this, so a bench that is already up must have its nginx
        # recreated here. Deleting the file under a running nginx leaves it serving the config it
        # parsed at start -- correct until the next reload, which then finds an empty conf.d and
        # takes every site to 502. `fm tools enable` is one such reload.
        if bench.get_services_running_status().get("nginx") == "running":
            bench.compose.up(services=["nginx"], detach=True, force_recreate=True, pull="never", stream=False)

        self.output.info(f"Removed generated nginx default.conf for {bench.name} (re-rendered on start)")

    @step(
        area="benches",
        order=18,
        does="move admin-tools credentials into the bench's \\[auth] table",
    )
    def _move_admin_tools_credentials(self, bench: MigrationBench):
        """Move the old top-level admin tools credentials into the [auth] table.

        The per-bench htpasswd file was renamed to <bench>.htpasswd, so the
        admin-tools one is dropped here; Bench.ensure_fm_nginx_confs() writes
        the new one on the next start or compose regeneration.
        """
        old_htpasswd = bench.path / "configs" / "nginx" / "conf" / "http_auth" / f"{bench.name}-admin-tools.htpasswd"
        if old_htpasswd.exists():
            old_htpasswd.unlink()

        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        if "admin_tools_username" not in doc and "admin_tools_password" not in doc:
            return

        old_user = doc.get("admin_tools_username")
        old_password = doc.get("admin_tools_password")

        if "admin_tools_username" in doc:
            del doc["admin_tools_username"]
        if "admin_tools_password" in doc:
            del doc["admin_tools_password"]

        # An [auth] table already present wins: it is the newer format.
        if "auth" not in doc:
            auth = tomlkit.table()
            auth["user"] = str(old_user) if old_user else "admin"
            if old_password:
                auth["password"] = str(old_password)
            auth["web"] = False
            auth["tools"] = True
            doc["auth"] = auth

        toml_document.save(config_path, doc)
        self.output.effect(f"Moved admin tools credentials into \\[auth] for {bench.name}")

    @step(
        area="benches",
        order=29,
        does="strip keys and tables retired from bench_config.toml",
    )
    def _drop_removed_config_keys(self, bench: MigrationBench):
        """Strip keys and whole tables that no longer exist from bench_config.toml.

        Driven by ``REMOVED_CONFIG_KEYS`` and ``REMOVED_CONFIG_TABLES``, the same tables the
        loader consults, so deleting a field or a table from the config models needs one line
        there and nothing here.

        ``[switch].search_replace`` never did anything: the switch pipeline runs no
        search-and-replace. ``[registry]`` went entirely, because every field in it existed
        only to run ``docker login``, and docker already owns that: ``~/.docker/config.json``
        holds credentials with multi-registry support and credential helpers fm cannot reach.
        A private registry is now a one-time ``docker login`` on the host, or a login step in
        CI, which every pull and push here inherits.

        Removing them here is what stops the file carrying them forward into a version that
        might read the names again and mean something different by them.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        dropped = []
        for table, keys in REMOVED_CONFIG_KEYS.items():
            section = doc.get(table)
            if not isinstance(section, MutableMapping):
                continue
            for key in sorted(keys):
                if key in section:
                    del section[key]
                    dropped.append(f"[{table}].{key}")

        for table in sorted(REMOVED_CONFIG_TABLES):
            if table in doc:
                del doc[table]
                dropped.append(f"[{table}]")

        if not dropped:
            return

        toml_document.save(config_path, doc)
        self.output.info(f"Dropped removed config {', '.join(dropped)} for {bench.name}")

    @step(
        area="benches",
        order=30,
        does="rename \\[migration_state] to \\[schema] in bench_config.toml",
    )
    def _rename_schema_table(self, bench: MigrationBench):
        """Rename `[migration_state]` to `[schema]`, and its `migrated_to` key to `version`,
        in bench_config.toml.

        Skipped once `[schema]` exists: a bench already on the new spelling, including one this
        step already ran on, must not have a stale `[migration_state]` clobber it on a later run.

        Every other key -- `last_migration_date`, any stray fm does not recognise -- carries
        over untouched: this only touches the table's name and the one key that changed shape.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        if "schema" in doc:
            return

        state = doc.get("migration_state")
        if not isinstance(state, MutableMapping):
            return

        if "migrated_to" in state:
            value = state.pop("migrated_to")
            if "version" not in state:
                state["version"] = value

        del doc["migration_state"]
        doc["schema"] = state

        toml_document.save(config_path, doc)
        self.output.info(f"Renamed \\[migration_state] to \\[schema] for {bench.name}")

    @step(
        area="benches",
        order=36,
        does="put the bench's AI agent daemon under supervisor instead of frappe's own unsupervised fork",
    )
    def _configure_flow_server(self, bench: MigrationBench):
        """Frappe forks `bench flow-server` from its own after_install/after_migrate hooks, detached
        from whichever container ran `bench new-site`/`migrate` -- nothing restarts it, so it dies
        with the container on every restart. `flow_server_manager = "supervisor"` in
        common_site_config.json is what stops frappe forking its own copy; `flow_server = true` in
        bench_config.toml is the record `BenchConfig.get_commmon_site_config_data` reads on every
        later `fmx update --reconfigure-common-site-config`, and what the supervisor template
        checks to keep rendering the `bench flow-server serve` program at all.

        Idempotent: an existing `flow_server` key is left alone (a bench an operator already
        turned off on a retried run stays off), and `BenchSupervisor.setup_supervisor(force=True)`
        always fully re-renders every split conf from the current config, so repeating this step
        rewrites the same bytes.
        """
        from frappe_manager.site_manager.bench_config import BenchConfig
        from frappe_manager.site_manager.modules.bench_supervisor import BenchSupervisor

        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        if "flow_server" not in doc:
            doc["flow_server"] = True
            toml_document.save(config_path, doc)

        common = bench.path / "workspace" / "frappe-bench" / "sites" / "common_site_config.json"
        if not common.exists():
            return
        try:
            data = json.loads(common.read_text())
        except Exception as e:
            self.output.warning(
                f"{bench.name}: could not read common_site_config.json ({e}); flow_server_manager left unset."
            )
            return
        if data.get("flow_server_manager") != "supervisor":
            data["flow_server_manager"] = "supervisor"
            write_text_atomic(common, json.dumps(data, indent=1))

        try:
            bc = BenchConfig.import_from_toml(config_path)
        except Exception as e:
            self.output.warning(
                f"{bench.name}: could not load bench_config.toml to re-render supervisor ({e}); "
                f"run 'fmx update {bench.name} --reconfigure-supervisor' by hand."
            )
            return

        if not bc.flow_server:
            return

        # docker_client unused by setup_supervisor's render/write path (no exec, no compose
        # call); a migration has no guarantee the bench is even running to hand it a real one.
        BenchSupervisor(None, bc, bench.name, output_handler=self.output).setup_supervisor(bench.path, force=True)
        self.output.effect(f"Supervised bench flow-server for {bench.name}")

    @step(
        area="benches",
        order=20,
        does="give every site on disk a \\[sites] entry and nest its database table under it",
    )
    def _write_sites_table(self, bench: MigrationBench):
        """Give every site ON DISK a `[sites."<site>"]` entry, and move `[database."<site>"]`
        under the one it already names.

        Two things, because the second rides on the write the first forces anyway. Before 1.0.0
        fm itself only ever created one site per bench, and when a bench had an entry in
        `[database]` it was keyed by that site's name -- but `bench new-site`, the only way to add
        a site before this release, never touched `[database]` at all, so a two-site bench had
        that table naming at most one of them. Trusting `[database]`'s keys (or the bench's own
        name) as "the sites" silently drops every other one; `read_sites_on_disk` is what still
        finds them, through the directory Frappe itself made for each. An entry with no keys is a
        bare `[sites."<name>"]` header, which round-trips and is exactly the record wanted for a
        site with no external database.

        `import_from_toml` reads only the new spelling, which is the established pattern here
        rather than a new risk: the same release renamed `dns_challenge_providers` to
        `dns_providers` and reads only that. A bench that gets this far carries the new shape, so
        there is nothing to fall back to, and a compatibility branch would land in the one function
        whose dual paths caused three separate bugs in this cycle.

        Idempotent, and it has to be: 1.0.0 is unreleased, so a bench recorded at `1.0.0.dev0`
        re-runs this migration (`1.0.0.dev0 < 1.0.0`) whenever one is triggered at all.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        sites = doc.get("sites")
        if not isinstance(sites, MutableMapping):
            sites = tomlkit.table(is_super_table=True)
            doc["sites"] = sites

        def site_entry(name: str) -> MutableMapping:
            entry = sites.get(name)
            if not isinstance(entry, MutableMapping):
                # A real table, NOT a super table: an empty super table renders only through its
                # children, so tomlkit drops it and the site with no external database, which is
                # exactly the one that needs recording, would leave no trace in the file.
                entry = tomlkit.table()
                sites[name] = entry
            return entry

        old = doc.get("database")
        moved = []
        if isinstance(old, MutableMapping):
            for site_name, database in old.items():
                if not isinstance(database, MutableMapping):
                    continue
                entry = site_entry(site_name)
                # A `database` already under the site wins: it is the migrated copy, and overwriting
                # it with the stale top-level one would undo a previous run of this step.
                if "database" not in entry:
                    entry["database"] = database
                    moved.append(site_name)
            del doc["database"]

        # Every site that actually EXISTS gets an entry, not only the one name `[database]` or
        # the bench's own name happened to carry: `bench new-site` never wrote either of those,
        # so a bench with two sites on disk had at most one of them nameable before this ran.
        # `on_disk` is the only place both are still visible. A table that already has entries is
        # topped up with whatever on-disk sites it is still missing, rather than skipped, so a
        # bench migrated partway (table written, second site added to it later) still catches up.
        on_disk = read_sites_on_disk(bench.path)
        if sites:
            full = {name: {} for name in (set(sites) | on_disk)}
            primary_name = resolve_primary_site(bench.name, full, on_disk=on_disk)
            to_seed = on_disk - set(sites)
        elif on_disk:
            primary_name = resolve_primary_site(bench.name, {name: {} for name in on_disk}, on_disk=on_disk)
            to_seed = set(on_disk)
        elif (host_bench_dir(bench.path) / "sites").is_dir():
            # Readable and holds no site: a `--bench-only` bench genuinely serves none, and
            # inventing one here is the same phantom by another route.
            primary_name = None
            to_seed = set()
        else:
            # Cannot tell (no workspace yet, unreadable): the pre-decoupling assumption is the only
            # answer available, and it is the right one for every bench this migration predates.
            primary_name = bench.name
            to_seed = {bench.name}

        created = sorted(to_seed)
        # Primary first, siblings after: no reader depends on the order (`_rewrite_deploy_history`
        # resolves its own primary rather than assuming one), but a table that lists the bench's
        # own site before the ones `bench new-site` added is the more useful one to skim by hand.
        if primary_name in created:
            created.remove(primary_name)
            created.insert(0, primary_name)
        for name in created:
            site_entry(name)
        primary = site_entry(primary_name) if primary_name else None

        # `alias_domains` was bench-level; moving it under the primary site preserves the same
        # routing with real attribution instead of inference. With no resolvable primary the key
        # STAYS on purpose: dropping it would lose the routing with nowhere to put it, and the
        # loader builds its input explicitly, so a leftover top-level key is inert rather than fatal.
        aliases = doc.get("alias_domains")
        moved_aliases = False
        if isinstance(aliases, MutableSequence) and primary is not None:
            # An existing per-site list wins, same rule as `database`: overwriting it would undo a
            # previous run of this step.
            if aliases and "alias_domains" not in primary:
                primary["alias_domains"] = aliases
                moved_aliases = True
            del doc["alias_domains"]

        if not moved and not created and not moved_aliases and not isinstance(old, MutableMapping):
            return

        toml_document.save(config_path, doc)
        if moved:
            self.output.info(f"Moved \\[database] under \\[sites] for {', '.join(moved)}")
        if created:
            self.output.info(f"Recorded site(s) {', '.join(created)} under \\[sites]")
        if not moved and not created and not moved_aliases:
            self.output.info(f"Dropped the empty \\[database] table for {bench.name}")
        if moved_aliases:
            self.output.info(f'Moved alias_domains under \\[sites."{primary_name}"]')

    @step(
        area="benches",
        order=21,
        does="remove \\[sites] entries for sites that no longer exist on disk",
    )
    def _drop_phantom_sites(self, bench: MigrationBench):
        """Remove `[sites."<name>"]` entries for sites that do not exist, left by this migration.

        An earlier revision of `_write_sites_table` seeded the entry under `bench.name`, which
        since 1.0.0 is the BENCH, not its site: a bench `shop` serving `shop.localhost` came out of
        every migration carrying a second, empty `[sites.shop]` that no directory ever backed. It
        is not cosmetic. `fm list` reported it as a site, `fm info` printed it with a default
        password, and `fm switch` iterated it into a DB lookup that raised mid-deploy, with the
        site already in maintenance mode and the workers already drained.

        Deliberately narrow, because this DELETES recorded state: an absent entry goes only when it
        RECORDS NOTHING -- no keys, or keys that are all empty. `alias_domains = []` is the shape
        the phantom actually has on disk, and treating "has a key" as "carries information" left
        every real one in place. An entry naming a `[database]`, real aliases or auth is something
        someone wrote down, and a site whose directory is merely missing keeps its record so the
        operator sees it (`fm info` already reports that case). Runs only when at least one recorded
        site DOES exist on disk, so a bench whose sites directory is unreadable -- which reads as
        "nothing exists" -- is never emptied out.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        sites = doc.get("sites")
        if not isinstance(sites, MutableMapping):
            return

        on_disk = read_sites_on_disk(bench.path)
        if not on_disk & set(sites):
            return

        phantoms = [
            name
            for name, entry in sites.items()
            if name not in on_disk and isinstance(entry, MutableMapping) and not any(entry.values())
        ]
        if not phantoms:
            return

        for name in phantoms:
            del sites[name]
        toml_document.save(config_path, doc)
        self.output.info(f"Dropped \\[sites] entries for {', '.join(phantoms)} (no such site on disk)")

    @step(
        area="benches",
        order=22,
        does="give every site's \\[sites] entry a database table naming its engine",
    )
    def _write_database_records(self, bench: MigrationBench):
        """Give every `[sites."<site>"]` entry a `[...database]` table naming its engine.

        "No table means fm's mariadb" was sound while there was exactly one managed engine. With
        postgres it degenerates into two unwritten facts -- which engine, and whose server -- one
        of them true only for historical reasons, and it produced a sites table where one site
        carried a `[database]` row and its neighbour did not purely because the engine differed.
        Every site states both now; `host` stays the managed/external switch.

        AFTER `_drop_phantom_sites`, and that ordering is load-bearing: a phantom is recognised by
        recording NOTHING (`not any(entry.values())`), so adding a table to every entry first would
        make every phantom look like a real record and leave it on disk for good.

        Idempotent like its neighbours: an entry that already names a type is left alone, which is
        what makes the re-run a `1.0.0.dev0` bench gets a no-op.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        sites = doc.get("sites")
        if not isinstance(sites, MutableMapping):
            return

        typed = []
        for site_name, entry in sites.items():
            if not isinstance(entry, MutableMapping):
                continue
            database = entry.get("database")
            if not isinstance(database, MutableMapping):
                database = tomlkit.table()
                entry["database"] = database
            if "type" not in database:
                database["type"] = "mariadb"
                typed.append(site_name)

        if not typed:
            return

        toml_document.save(config_path, doc)
        self.output.info(f"Recorded the database engine for {', '.join(typed)}")

    @step(
        area="benches",
        order=28,
        does="write default_site in common_site_config.json when the bench has none",
    )
    def _backfill_default_site(self, bench: MigrationBench):
        """Write `default_site` when the bench has none, so the answer stops being a guess.

        `default_site` in `common_site_config.json` is the one place "which site is meant when
        none is named" is written down: `bench use` writes it, frappe's CLI reads it, and
        `resolve_primary_site` now reads it ahead of its own name-shaped rules. Those rules
        reconstruct fm's creation convention from string shapes, and on a bench recording a site
        named after itself they picked a site `bench --site` could not open.

        So resolve once by those rules and record the answer. A bench created before fm wrote the
        key, or one whose file was lost, gets a fact instead of a guess that has to be re-derived
        on every command.

        Written host-side, not through `bench use`: this is a key in a host-mounted JSON file, so
        it needs no running container, which a migration cannot assume it has.

        Never overwrites. An existing value is the operator's or frappe's answer, including one set
        by `bench use` after create, and this step exists to fill a gap rather than to take the
        decision back.

        Written atomically (`write_text_atomic`), not `common.write_text`: every container in the
        bench reads this file as authoritative, and this step took no backup before overwriting
        it, so a disk-full or interrupted write mid-`write_text` used to leave the ONLY copy
        truncated with nothing to restore from.
        """
        common = bench.path / "workspace" / "frappe-bench" / "sites" / "common_site_config.json"
        if not common.exists():
            return

        try:
            data = json.loads(common.read_text())
        except Exception as e:
            self.output.warning(f"{bench.name}: could not read common_site_config.json ({e}); leaving default_site alone.")
            return

        if data.get("default_site"):
            return

        # `site_names` falls back to the bench's own name, so this is never empty and
        # `resolve_primary_site` always answers with either a recorded site or `None`.
        sites = {name: {} for name in bench.site_names}
        resolved = resolve_primary_site(bench.name, sites)
        if not resolved:
            # Genuinely ambiguous: several sites, none named after the bench. Recording a guess
            # here would put fm's choice beyond the operator's sight, and the address form
            # (`fm shell BENCH/SITE`) is what resolves it instead.
            return

        data["default_site"] = resolved
        write_text_atomic(common, json.dumps(data, indent=1))
        self.output.effect(f"Recorded default_site = {resolved} for {bench.name}")

    @step(
        area="benches",
        order=26,
        does='turn a surviving \\[switch].migrate = "auto" into true',
    )
    def _rewrite_switch_migrate(self, bench: MigrationBench):
        """Turn a surviving `[switch].migrate = "auto"` into `true`.

        The value is gone from the model: it probed the new image for pending patches and app
        version drift and skipped the migration when it found neither, but a DocType field change
        ships with neither, so it reported clean while `bench migrate` would still have synced the
        schema. `SwitchConfig.migrate` is a plain bool now, and `"auto"` fails validation, which
        takes the WHOLE bench config down rather than just that key.

        It becomes `true`, never `false`. `"auto"` meant "migrate when it is needed", so the only
        reading that cannot lose a schema change is the one that migrates. Turning it off silently
        would do exactly what deleting the mode was meant to prevent.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        switch = doc.get("switch")
        if not isinstance(switch, MutableMapping) or switch.get("migrate") != "auto":
            return

        switch["migrate"] = True
        toml_document.save(config_path, doc)
        self.output.info(f'Rewrote \\[switch].migrate from "auto" to true for {bench.name}')

    @step(
        area="benches",
        order=27,
        does="fold the retired maintenance_mode keys into a single \\[switch].maintenance key",
    )
    def _rewrite_switch_maintenance(self, bench: MigrationBench):
        """Translate the retired `[switch].maintenance_mode`/`maintenance_mode_phases` (never
        released -- added and removed within this cycle, absent from 0.19.0/0.20.0) into the
        single `maintenance` key, then drop both.

        `maintenance_mode = false` or an empty `maintenance_mode_phases` meant "no page", which
        is exactly `maintenance = "never"`; translated only when `maintenance` is not already
        set, since an explicit new-style key always wins over a stale old-style one. Every other
        combination (the all-default case included) needs no key at all: the model's own default
        is already `"drain"`. Both old keys are then removed regardless of whether anything was
        translated, since they carry no meaning any more and a dev-build bench must not keep
        tripping the unrecognised-key warning once it reaches the current version.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        switch = doc.get("switch")
        if not isinstance(switch, MutableMapping):
            return
        if "maintenance_mode" not in switch and "maintenance_mode_phases" not in switch:
            return

        if "maintenance" not in switch:
            mode_val = switch.get("maintenance_mode", True)
            phases_val = switch.get("maintenance_mode_phases", ["migrate"])
            if not mode_val or list(phases_val) == []:
                switch["maintenance"] = "never"

        switch.pop("maintenance_mode", None)
        switch.pop("maintenance_mode_phases", None)

        toml_document.save(config_path, doc)
        self.output.info(f"Translated \\[switch] maintenance_mode/maintenance_mode_phases for {bench.name}")

    @step(
        area="benches",
        order=23,
        does="rename tag-era \\[deploy_state] keys to the image spelling the loader reads",
    )
    def _rename_deploy_tag_keys(self, bench: MigrationBench):
        """Rename tag-era ``[deploy_state]`` keys to the image spelling the loader reads.

        Early 0.20 dev builds recorded ``current_tag``/``previous_tag`` and a ``tag`` on each
        history row; the pipeline later moved to full image references and renamed the fields
        to ``current_image``/``previous_image``/``image`` -- without a migration, so a tag-era
        bench failed ``DeployStateEntry`` validation (``image Field required``) on every
        ``fm list`` and its rollback data was unreadable by ``fm switch --previous``. The
        recorded values were already full references, so this is a pure key rename.

        A row somehow carrying BOTH spellings keeps ``image`` and drops ``tag``: the old key is
        not an unknown fm retains evidence of, it is the stale spelling of a key fm owns.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        state = doc.get("deploy_state")
        if not isinstance(state, MutableMapping):
            return

        renamed = 0
        for old, new in (("current_tag", "current_image"), ("previous_tag", "previous_image")):
            if old in state:
                value = state.pop(old)
                if new not in state:
                    state[new] = value
                renamed += 1

        history = state.get("history")
        if isinstance(history, MutableSequence):
            for row in history:
                if isinstance(row, MutableMapping) and "tag" in row:
                    value = row.pop("tag")
                    if "image" not in row:
                        row["image"] = value
                    renamed += 1

        if renamed:
            toml_document.save(config_path, doc)
            self.output.info(f"Renamed {renamed} tag-era deploy_state key(s) to the image spelling for {bench.name}")

    @step(
        area="benches",
        order=24,
        does="file each recorded deploy's database dump under the site it was taken from",
    )
    def _rewrite_deploy_history(self, bench: MigrationBench):
        """File each recorded deploy's DB dump under the SITE it was taken from.

        A deploy row carried one `backup = "<path>"` because the pipeline dumped one database.
        It now carries `backups = {"<site>" = "<path>"}`, because a bench serving several sites
        gets a dump per schema and a rollback has to restore all of them.

        The primary site is the correct key for every existing row, and not by assumption: a
        pre-0.20 bench served exactly one site, and the dump in that row came from the only
        schema there was. `_write_sites_table` has already run and may now record siblings beside
        it, so this resolves the primary explicitly rather than taking the table's first key --
        insertion order there is that step's implementation detail, not a promise this one may rely on.

        `DeployStateEntry` forbids extra keys, so a row still spelling `backup` does not load
        with a stale field, it refuses the whole config. That is why this rewrites rather than
        leaving the old key for a reader to ignore.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        state = doc.get("deploy_state")
        if not isinstance(state, MutableMapping):
            return
        history = state.get("history")
        if not isinstance(history, MutableSequence):
            return

        primary = bench.name
        sites = doc.get("sites")
        if isinstance(sites, MutableMapping) and sites:
            primary = (
                resolve_primary_site(bench.name, {name: {} for name in sites}, on_disk=read_sites_on_disk(bench.path))
                or bench.name
            )

        moved = 0
        for row in history:
            if not isinstance(row, MutableMapping) or "backup" not in row:
                continue
            dump = row.pop("backup")
            # A row recorded with no dump (`backup = None`, a deploy that skipped the backup)
            # becomes an empty mapping rather than one pointing at nothing.
            table = tomlkit.inline_table()
            if dump:
                table[primary] = dump
                moved += 1
            row["backups"] = table

        if moved or any(isinstance(r, MutableMapping) and "backups" in r for r in history):
            toml_document.save(config_path, doc)
            if moved:
                self.output.info(f'Filed {moved} recorded deploy dump(s) under \\[sites."{primary}"] for {bench.name}')

    @staticmethod
    def _nginx_image_snapshot(image: str) -> str | None:
        """``<repo>-nginx:<tag>``, frozen exactly as ``BakeManager.nginx_image_ref`` derives it
        at the moment this migration was written.

        Inlined, not imported: a migration is a time capsule (see the note at
        ``frappe_manager/__init__.py:16-18``) and a LATER commit deletes that derivation outright
        once every reader stops re-deriving it, so importing it here would break the day it goes.
        This step is the one place that still needs the rule, to record -- once, permanently --
        the nginx companion of every pre-existing deploy record, because that fact becomes
        unrecoverable the moment the derivation it depends on is gone.

        Every record this runs against predates fm's digest support (a later commit adds it), so
        the digest/no-explicit-tag refusals ``nginx_image_ref`` raises never apply to real data
        here; this returns ``None`` instead of raising, so one malformed record cannot fail the
        whole migration.
        """
        without_digest, has_digest, _digest = image.partition("@")
        if has_digest:
            return None
        domain = None
        rest = without_digest
        if "/" in without_digest:
            first, remainder = without_digest.split("/", 1)
            if "." in first or ":" in first or first == "localhost":
                domain = first
                rest = remainder
        head, sep, last = rest.rpartition("/")
        if ":" not in last:
            return None
        name, _, tag = last.rpartition(":")
        if not name or not tag:
            return None
        path = f"{head}/{name}" if sep else name
        full_name = f"{domain}/{path}" if domain else path
        return f"{full_name}-nginx:{tag}"

    @step(
        area="benches",
        order=25,
        does="reshape \\[deploy_state] into \\[deployments] records",
    )
    def _reshape_deploy_state_to_deployments(self, bench: MigrationBench):
        """``[deploy_state]`` becomes ``[deployments]``: one ``Deployment`` record (``app_image``,
        ``nginx_image``, ``deployed_at``, ``migrate_status``, ``backups``) used three times
        (``current``, ``previous``, each ``history[]`` row) instead of six flat keys saying two
        things.

        Ordering: must run AFTER ``_rename_deploy_tag_keys`` and ``_rewrite_deploy_history``.
        Both still manipulate the OLD flat shape (tag-era key spellings; the single `backup`
        string), so this step has to see a config already normalized to
        `current_image`/`previous_image`/`image` and `backups` before reshaping those flat keys
        into records -- reshaping first would leave a tag-era or single-backup config nowhere to
        land.

        `current_image`/`previous_image` carried no `deployed_at`/`migrate_status`/`backups` of
        their own in the old shape -- only `history[]` rows did. Building a full record for each
        means finding that row: matched by image, taking the LAST match, because the old shape's
        own ambiguity (deploying the same image twice makes more than one row match) is exactly
        what full records fix going forward, but resolving it for data recorded under the OLD
        shape has no better answer than the one the runtime already used
        (`_find_current_deploy_backups`, pre-reshape).

        Backfills `nginx_image` on EVERY record (`current`, `previous`, every history row) via
        `_nginx_image_snapshot` above, because after the label-based lookup lands and
        `nginx_image_ref` is deleted, the derivation is gone for good and an old release with no
        recorded companion becomes un-rollback-able.

        Idempotent: 1.0.0 is unreleased, so this re-runs on every `fm migrate` a dev build
        triggers. A bench already reshaped (or one where `[deployments]` was somehow written by
        hand) has no `[deploy_state]` left for this to act on, EXCEPT the one case where both
        tables coexist -- there `[deploy_state]` is superseded dead weight and is simply dropped.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        state = doc.get("deploy_state")
        if not isinstance(state, MutableMapping):
            return

        if "deployments" in doc:
            # Already reshaped (or hand-authored): [deploy_state] is superseded, never read again.
            del doc["deploy_state"]
            toml_document.save(config_path, doc)
            self.output.info(f"Dropped superseded \\[deploy_state] for {bench.name}")
            return

        history_data = state.get("history")
        history_list = list(history_data) if isinstance(history_data, MutableSequence) else []

        def _last_matching(image) -> MutableMapping | None:
            if not image:
                return None
            for row in reversed(history_list):
                if isinstance(row, MutableMapping) and row.get("image") == image:
                    return row
            return None

        def _build_record(image: str, matched: MutableMapping | None):
            record = tomlkit.table()
            record.add("app_image", image)
            nginx = self._nginx_image_snapshot(image)
            if nginx:
                record.add("nginx_image", nginx)
            record.add("deployed_at", (matched.get("deployed_at") if matched else None) or state.get("last_deploy_at") or "")
            record.add("migrate_status", (matched.get("migrate_status") if matched else None) or "migrated")
            backups = matched.get("backups") if matched else None
            if isinstance(backups, MutableMapping) and len(backups):
                bt = tomlkit.inline_table()
                for site, path in backups.items():
                    bt[site] = path
                record.add("backups", bt)
            return record

        current_image = state.get("current_image")
        previous_image = state.get("previous_image")

        known_keys = {"current_image", "previous_image", "last_deploy_at", "history"}
        extras = {key: value for key, value in state.items() if key not in known_keys}

        if not current_image and not previous_image and not history_list and not extras:
            # Nothing worth carrying over -- an empty [deployments] table would just be scaffolding
            # nothing ever reads (`deployments_data and isinstance(...)` treats an empty table as
            # absent anyway, the same way the old reader treated an empty [deploy_state]).
            del doc["deploy_state"]
            toml_document.save(config_path, doc)
            self.output.info(f"Dropped empty \\[deploy_state] for {bench.name}")
            return

        deployments = tomlkit.table()
        last_at = state.get("last_deploy_at")
        if last_at:
            deployments.add("last_at", last_at)
        if current_image:
            deployments.add("current", _build_record(current_image, _last_matching(current_image)))
        if previous_image:
            deployments.add("previous", _build_record(previous_image, _last_matching(previous_image)))

        if history_list:
            new_history = tomlkit.aot()
            for row in history_list:
                if not isinstance(row, MutableMapping):
                    continue
                new_row = tomlkit.table()
                image = row.get("image")
                if image is not None:
                    new_row.add("app_image", image)
                    nginx = self._nginx_image_snapshot(image)
                    if nginx:
                        new_row.add("nginx_image", nginx)
                for key in ("deployed_at", "migrate_status", "backups"):
                    if key in row:
                        new_row.add(key, row[key])
                # Anything else on the row (a genuine stray fm does not recognise) is retained
                # verbatim: Deployment is extra="allow", same as its predecessor.
                for key, value in row.items():
                    if key not in ("image", "deployed_at", "migrate_status", "backups"):
                        new_row.add(key, value)
                new_history.append(new_row)
            deployments.add("history", new_history)

        for key, value in extras.items():
            deployments.add(key, value)

        doc["deployments"] = deployments
        del doc["deploy_state"]
        toml_document.save(config_path, doc)
        self.output.info(f"Reshaped \\[deploy_state] into \\[deployments] for {bench.name}")

    @step(
        area="benches",
        order=19,
        does="bring the bench's TLS config into the \\[ssl] table shape the loader reads",
    )
    def _rewrite_ssl_table(self, bench: MigrationBench):
        """Bring a bench's TLS configuration into the one shape the loader reads: an [ssl]
        table holding a certificate array and labelled DNS-01 credential sets.

        0.19 wrote the certificate array and the credential table at the TOP LEVEL of
        bench_config.toml and no later migration moved them under [ssl]. The loader only
        ever looks in [ssl], so one of those benches loads with zero certificates and the
        next save deletes the orphaned keys outright: the whole TLS configuration gone,
        silently. Relocating them is the point of this step.

        A credential stored on a certificate moves too. It was unreachable at issuance,
        because the resolver reads the credential sets and never the certificate, and it
        outlived revocation of the certificate carrying it.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        changes: list[str] = []

        ssl = doc.get("ssl")
        if ssl is not None and not isinstance(ssl, MutableMapping):
            # 0.19 tolerated an `ssl` that was an array rather than a table (its own transform
            # bailed on one). Nothing can be merged into that shape, and replacing it would throw
            # away whatever it holds, so the file is left for a human to look at.
            self.logger.debug(f"[_rewrite_ssl_table] {bench.name}: [ssl] is not a table, skipping")
            return

        def ssl_table() -> MutableMapping:
            nonlocal ssl
            if ssl is None:
                ssl = tomlkit.table()
                doc["ssl"] = ssl
            return ssl

        def dns_providers_table() -> MutableMapping:
            target = ssl_table()
            providers = target.get("dns_providers")
            if not isinstance(providers, MutableMapping):
                providers = tomlkit.table()
                target["dns_providers"] = providers
            return providers

        for old_key, new_key in (("ssl_certificates", "certificates"), ("dns_providers", "dns_providers")):
            if old_key not in doc:
                continue
            relocated = doc[old_key]
            del doc[old_key]
            target = ssl_table()
            if new_key in target:
                # [ssl] already holds the copy the loader reads, so this one has never been loaded
                # by any version and there is nothing in it to keep.
                changes.append(f"dropped the orphaned top-level {old_key}")
            else:
                target[new_key] = relocated
                changes.append(f"moved top-level {old_key} into \\[ssl].{new_key}")

        if ssl is not None and "dns_challenge_providers" in ssl:
            renamed = ssl["dns_challenge_providers"]
            del ssl["dns_challenge_providers"]
            if "dns_providers" in ssl:
                changes.append("dropped \\[ssl].dns_challenge_providers, shadowed by dns_providers")
            else:
                ssl["dns_providers"] = renamed
                changes.append("renamed \\[ssl].dns_challenge_providers to dns_providers")

        certificates = ssl.get("certificates") if ssl is not None else None

        for certificate in certificates or []:
            if not isinstance(certificate, MutableMapping):
                continue

            domain = certificate.get("domain") or bench.name
            cert_changes: list[str] = []

            # Before the sweep below, which drops the email that belongs with these credentials.
            api_token = certificate.get("api_token")
            api_key = certificate.get("api_key")

            if api_token or api_key:
                providers = dns_providers_table()
                if DEFAULT_DNS_LABEL in providers:
                    cert_changes.append(f"dropped a redundant {DEFAULT_DNS_LABEL} credential")
                else:
                    entry = tomlkit.table()
                    entry["provider"] = DEFAULT_DNS_LABEL
                    email = certificate.get("email")
                    if email and _carryable_email(email):
                        entry["email"] = email
                    if api_token:
                        entry["api_token"] = api_token
                    if api_key:
                        entry["api_key"] = api_key
                    providers[DEFAULT_DNS_LABEL] = entry
                    cert_changes.append(f"credential moved into \\[ssl].dns_providers.{DEFAULT_DNS_LABEL}")
                for key in ("api_token", "api_key"):
                    if key in certificate:
                        del certificate[key]

            dropped = []
            for key in DEAD_CERTIFICATE_KEYS:
                if key in certificate:
                    del certificate[key]
                    dropped.append(key)
            if dropped:
                cert_changes.append(f"dropped {', '.join(dropped)}")

            if cert_changes:
                changes.append(f"{domain}: {'; '.join(cert_changes)}")

        if not changes:
            return

        toml_document.save(config_path, doc)
        self.output.effect(f"Rewrote \\[ssl] config for {bench.name}: {', '.join(changes)}")

    @step(
        area="benches",
        order=35,
        does="normalize the pre-1.0.0 tomlkit repr spelling of enum values in bench_config.toml",
    )
    def _normalize_enum_repr_values(self, bench: MigrationBench):
        """Undo tomlkit 0.15.3+'s str-subclass-Enum bug on disk: that tomlkit writes a
        `(str, Enum)` member's Python repr ("RestartPolicyEnum.on_failure") instead of its value
        ("on-failure") onto disk (see the tomlkit pin in pyproject.toml). `BenchConfig`'s readers
        now accept that spelling (`coerce_enum_repr`, utils/config_keys.py), but a bench that
        never saves again would otherwise carry it forever; this makes the on-disk text match
        what a current save produces, once, here.

        Idempotent: `coerce_enum_repr` only matches the repr spelling, so a value already clean
        (or genuinely invalid, which this leaves for the loader's own validation) is untouched.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        changed = False

        def normalize(container: MutableMapping, key: str, enum_cls: type[Enum]) -> None:
            nonlocal changed
            if key not in container:
                return
            coerced = coerce_enum_repr(container[key], enum_cls)
            if isinstance(coerced, enum_cls):
                container[key] = coerced.value
                changed = True

        normalize(doc, "environment", FMBenchEnvType)
        normalize(doc, "restart_policy", RestartPolicyEnum)

        ssl = doc.get("ssl")
        if isinstance(ssl, MutableMapping):
            for certificate in ssl.get("certificates") or []:
                if isinstance(certificate, MutableMapping):
                    normalize(certificate, "ssl_type", SUPPORTED_SSL_TYPES)
                    normalize(certificate, "challenge_type", LETSENCRYPT_PREFERRED_CHALLENGE)
            providers = ssl.get("dns_providers")
            if isinstance(providers, MutableMapping):
                for provider_entry in providers.values():
                    if isinstance(provider_entry, MutableMapping):
                        normalize(provider_entry, "provider", DNS_PROVIDER)

        if not changed:
            return

        toml_document.save(config_path, doc)
        self.output.effect(f"Normalized enum value spelling in {bench.name}'s bench_config.toml")

    def _admin_tools_and_config_services(self):
        # First: it is a small file rewrite, and it must not be skipped because the engine
        # upgrade below failed on an unrelated container.
        self._relocate_global_dns_credentials()
        # After the credential relocation: a config carrying both a legacy [cloudflare] table
        # and [migration_state] then backs the file up only once -- see the guard inside this
        # step -- from whichever of the two ran first and actually mutated it.
        self._rename_global_schema_table()
        self._upgrade_global_db_engine()

    @step(
        area="ssl",
        order=1,
        does="move the global Cloudflare credential into the labelled DNS provider table",
        changes="fmx's own config file",
        irreversible=False,
        undo="restore the backed-up config file",
    )
    def _relocate_global_dns_credentials(self):
        """Move the global [cloudflare] table in fm_config.toml into [ssl.dns_providers.cloudflare].

        Global credentials are labelled sets now, exactly like the bench-scoped ones, so the
        default Cloudflare account becomes the set labelled cloudflare instead of a table of
        its own. `FMCloudflareConfig` and the table it read are gone from the model, so a file
        left unconverted loses its credential the next time fm writes the file.

        Raw tomlkit rather than FMConfigManager on purpose: a migration runs against whatever
        version is on disk, and the model can no longer represent what is being read here.
        """
        config_path = CLI_FM_CONFIG_PATH

        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        legacy = doc.get("cloudflare")

        if not isinstance(legacy, MutableMapping):
            return

        ssl = doc.get("ssl")
        if ssl is not None and not isinstance(ssl, MutableMapping):
            self.logger.debug("[_relocate_global_dns_credentials] [ssl] is not a table, skipping")
            return

        self.backup_manager.backup(config_path)

        if ssl is None:
            ssl = tomlkit.table()
            doc["ssl"] = ssl

        providers = ssl.get("dns_providers")
        if not isinstance(providers, MutableMapping):
            providers = tomlkit.table()
            ssl["dns_providers"] = providers

        api_token = legacy.get("api_token")
        api_key = legacy.get("api_key")

        if DEFAULT_DNS_LABEL in providers:
            self.output.effect(
                f"Dropped the legacy global \\[cloudflare] table; \\[ssl.dns_providers.{DEFAULT_DNS_LABEL}] already "
                "holds a credential and wins",
            )
        elif api_token or api_key:
            entry = tomlkit.table()
            entry["provider"] = DEFAULT_DNS_LABEL
            email = legacy.get("email")
            if email:
                entry["email"] = email
            if api_token:
                entry["api_token"] = api_token
            if api_key:
                entry["api_key"] = api_key
            providers[DEFAULT_DNS_LABEL] = entry
            self.output.effect(f"Moved the global Cloudflare credential into \\[ssl.dns_providers.{DEFAULT_DNS_LABEL}]")
        else:
            # Nothing to carry over. A credential-less set is not written, because the config
            # writer drops one anyway and the resolver treats it as absent.
            self.output.info("Dropped the legacy global \\[cloudflare] table, which held no credential")

        del doc["cloudflare"]

        if len(providers) == 0:
            del ssl["dns_providers"]
        if len(ssl) == 0:
            del doc["ssl"]

        toml_document.save(config_path, doc)

    @step(
        area="config",
        order=2,
        does="rename \\[migration_state] to \\[schema] in fmx's own config file",
        changes="fmx's own config file",
        undo="restore the backed-up config file",
    )
    def _rename_global_schema_table(self):
        """Rename `[migration_state]` to `[schema]` in fm_config.toml, folding the pre-rename
        `migrated_to` then `system_migrated_to` keys into `version`.

        Skipped once `[schema]` exists, the same guard as the bench-scope rename: a config
        already on the new spelling must not have a stale `[migration_state]` clobber it.

        Backs the file up only when nothing already has this run: `_relocate_global_dns_
        credentials` may already have backed up and rewritten the same file ahead of this call,
        and a second `backup()` for the same path would copy that ALREADY-mutated file over the
        pristine one `BackupManager` keeps at one fixed, unversioned destination per source path.
        """
        config_path = CLI_FM_CONFIG_PATH
        if not config_path.exists():
            return

        doc = tomlkit.parse(config_path.read_text())
        if "schema" in doc:
            return

        state = doc.get("migration_state")
        if not isinstance(state, MutableMapping):
            return

        if not any(backup.src == config_path for backup in self.backup_manager.backups):
            self.backup_manager.backup(config_path)

        for legacy_key in ("migrated_to", "system_migrated_to"):
            if legacy_key in state:
                value = state.pop(legacy_key)
                if "version" not in state:
                    state["version"] = value

        del doc["migration_state"]
        doc["schema"] = state

        toml_document.save(config_path, doc)
        self.output.info("Renamed \\[migration_state] to \\[schema] in the global fmx config")

    def _global_db_engine(self) -> dict | None:
        compose_file_manager = self.services_manager.compose_file_manager
        if not compose_file_manager.exists():
            return None
        services = compose_file_manager.yml.get("services") or {}
        engine = services.get("global-db")
        if not engine or "image" not in engine:
            return None
        return engine

    @staticmethod
    def _mariadb_volume_source(engine: dict) -> str | None:
        for volume in engine.get("volumes") or []:
            if isinstance(volume, str) and volume.endswith(":/var/lib/mysql"):
                return volume.split(":", 1)[0]
        return None

    def _global_db_datadir(self, engine: dict) -> Path | None:
        """Host path of global-db's datadir, when it is a bind mount. None for a named volume
        (macOS, or a legacy Linux install predating the bind mount) -- see `_global_db_volume`
        for that shape's backup/gate/rollback target instead.
        """
        source = self._mariadb_volume_source(engine)
        if not source or not source.startswith((".", "/")):
            return None
        compose_dir = self.services_manager.compose_file_manager.compose_path.parent
        return (compose_dir / source).resolve()

    def _global_db_volume(self, engine: dict) -> str | None:
        """Real daemon volume name for global-db's datadir, when it is a named volume rather
        than a bind mount. `_mariadb_volume_source` only ever returns the compose-file KEY,
        which on a renamed (1.0.0+) install is NOT what docker calls the volume -- the rename
        gives it an explicit top-level `name:` (NEW_VOLUME_NAME) precisely so the daemon object
        survives the key change, so the key alone would silently talk to the wrong volume.
        """
        if self._global_db_datadir(engine) is not None:
            return None
        key = self._mariadb_volume_source(engine)
        if key is None:
            return None
        top_level = (self.services_manager.compose_file_manager.yml.get("volumes") or {}).get(key) or {}
        explicit_name = top_level.get("name") if isinstance(top_level, dict) else None
        if explicit_name:
            return explicit_name
        # No explicit name: a legacy, pre-rename compose, where compose itself decides the
        # on-daemon name -- project-prefixed unless the key already happens to be the bare
        # daemon name (the same ambiguity `OLD_VOLUME_CANDIDATES` exists to cover).
        for candidate in (f"services_{key}", key):
            if self._volume_exists(candidate):
                return candidate
        return key

    def _datadir_version_stamp(self, engine: dict) -> tuple[int, int] | None:
        """Major/minor `UPGRADE_INFO_FILENAMES` records in the datadir itself, never the
        compose image: a halted half-migration can rewrite the compose image before the engine
        ever boots on it, which is what let the image lie "already upgraded" (B131). Missing or
        unreadable counts as NOT upgraded, so the backup below is taken rather than skipped.
        """
        datadir = self._global_db_datadir(engine)
        if datadir is not None:
            for filename in UPGRADE_INFO_FILENAMES:
                try:
                    text = (datadir / filename).read_text()
                except OSError:
                    continue
                return _major_minor(text)
            return None
        volume = self._global_db_volume(engine)
        return self._named_volume_version_stamp(volume) if volume else None

    @staticmethod
    def _named_volume_version_stamp(volume: str) -> tuple[int, int] | None:
        for filename in UPGRADE_INFO_FILENAMES:
            try:
                output = run_command_with_exit_code(
                    ["docker", "run", "--rm", "-v", f"{volume}:/data:ro", "alpine", "cat", f"/data/{filename}"],
                    stream=False,
                )
            except Exception:
                continue
            return _major_minor("".join(output.stdout))  # type: ignore[union-attr]
        return None

    def _engine_already_upgraded(self, engine: dict, target_image: str) -> bool:
        # Cheap first check, kept -- but no longer the only one (B131): a compose image that
        # already matches can still belong to a half-migration that never actually ran the
        # engine on it, so the datadir's own stamp has to agree before this skips anything.
        if str(engine.get("image")) != target_image:
            return False
        stamp = self._datadir_version_stamp(engine)
        target_version = _major_minor(target_image.split("@", 1)[0])
        return stamp is not None and target_version is not None and stamp >= target_version

    def _backup_global_db_before_upgrade(self) -> None:
        """The pre-upgrade datadir/volume copy, taken with the engine already stopped.

        Measured live, 10.6 and 11.8 alike: an IDLE engine under `FLUSH TABLES WITH READ LOCK`
        leaves its redo log sequence number frozen solid for the whole lock, but a DIRTY buffer
        pool (writes made just before the lock) keeps the sequence number climbing, and a
        `.ibd` file's checksum keeps changing at every sample -- same byte size throughout --
        WHILE THE LOCK IS STILL HELD. The lock blocks new CLIENT writes; it does nothing to
        InnoDB's own purge and page-cleaner threads, which keep rewriting already-allocated
        pages from that backlog for as long as it takes to drain, open-ended on a loaded host.
        Those rewrites are not tied to any write the lock can see, so no redo/LSN comparison
        can tell one apart from a torn page either. (An e2e run once read an identical-shaped
        message -- a `.ibd` not a whole page multiple -- as live proof of this during a HELD
        lock; that specific instance turned out to be the same compressed-tablespace false
        positive `_verify_datadir_copy` no longer raises, so it is not cited as evidence here.
        The LSN-climbing/checksum-changing measurement above is independent of that check and
        stands on its own.) A lock around a copy of a STOPPED engine protects nothing further,
        so this refuses outright unless the engine is actually down
        (`_confirm_global_db_stopped`) rather than racing a backlog that may still be draining.

        Idempotent per migration run: `_upgrade_global_db_engine` calls this once, right after
        confirming the stop and before rewriting the compose file's image. A direct call into
        it (a retry, or a test) gets the cached result instead of a second copy.
        """
        if getattr(self, "_pre_upgrade_backup_done", False):
            return
        self._pre_upgrade_backup_done = True
        self._pre_upgrade_datadir_backup = None
        self._pre_upgrade_volume_backup = None

        engine = self._global_db_engine()
        if engine is None:
            return

        target_image = upstream_images()["mariadb"]
        if self._engine_already_upgraded(engine, target_image):
            return

        if bool(self.migration_executor) and (
            self.migration_executor.skip_backup or self.migration_executor.skip_db_backup
        ):
            return

        datadir = self._global_db_datadir(engine)
        volume = None if datadir is not None else self._global_db_volume(engine)
        if datadir is None and volume is None:
            return

        # The guard this whole function exists for: refuses rather than silently taking a
        # cold-copy-shaped read of files a live engine can still be rewriting. Protects a
        # direct/retry call into this function too, not just a caller that forgot to stop first.
        self._confirm_global_db_stopped(self.services_manager.compose_file_manager)

        if datadir is not None:
            self._pre_upgrade_datadir_backup = self._copy_datadir_with_disk_gate(datadir)
            record_datadir_backup(
                self.backup_manager.restore_manifest,
                self._pre_upgrade_datadir_backup,
                datadir,
                self._engine_rollback_state.old_image,
            )
            return
        self._pre_upgrade_volume_backup = self._copy_volume_with_disk_gate(volume)
        record_volume_backup(
            self.backup_manager.restore_manifest,
            self._pre_upgrade_volume_backup,
            volume,
            self._engine_rollback_state.old_image,
        )

    def _choose_disk_tier(self, datadir: Path, session_dir: Path) -> dict:
        """Three tiers, decided before anything is written: room for a full copy (reflink makes
        this nearly free, so the floor alone is the bar when it is available), room only for a
        compressed archive, or neither.
        """
        total_bytes = dir_size(datadir)
        session_dir.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(session_dir).free
        reflink = self._probe_reflink(datadir, session_dir)

        copy_floor = DISK_SAFETY_FLOOR_BYTES if reflink else total_bytes + DISK_SAFETY_FLOOR_BYTES
        if free_bytes >= copy_floor:
            return {
                "tier": "copy",
                "total_bytes": total_bytes,
                "free_bytes": free_bytes,
                "reflink": reflink,
                "take_bytes": copy_floor,
            }

        estimated_archive_bytes = self._estimate_archive_bytes(datadir, total_bytes)
        if free_bytes >= estimated_archive_bytes + DISK_SAFETY_FLOOR_BYTES:
            return {
                "tier": "archive",
                "total_bytes": total_bytes,
                "free_bytes": free_bytes,
                "estimated_archive_bytes": estimated_archive_bytes,
                "reflink": reflink,
                "take_bytes": estimated_archive_bytes + DISK_SAFETY_FLOOR_BYTES,
            }

        raise FrappeManagerException(
            "Not enough disk space to safely take the stopped-engine pre-upgrade copy: the "
            f"datadir is {format_size(total_bytes)}, an archive would be about "
            f"{format_size(estimated_archive_bytes)}, and only {format_size(free_bytes)} is free "
            f"at {session_dir}. Free up space, or accept an upgrade with no way back by "
            "re-running with --skip-db-backup."
        )

    @staticmethod
    def _probe_reflink(datadir: Path, session_dir: Path) -> bool:
        """`cp --reflink=always` on one real file: exit 0 means the pair of filesystems share
        extents, which is what makes tier one's full copy nearly free. Never assumed -- ext4
        refuses it outright (measured), where xfs/btrfs/apfs can allow it.
        """
        sample = next((p for p in datadir.rglob("*") if p.is_file()), None)
        if sample is None:
            return False
        probe_dest = session_dir / f".reflink-probe-{os.getpid()}"
        try:
            output = run_command_with_exit_code(
                ["cp", "--reflink=always", str(sample), str(probe_dest)], stream=False, expected_failure=True
            )
        except Exception:
            return False
        finally:
            probe_dest.unlink(missing_ok=True)
        return output.exit_code == 0  # type: ignore[union-attr]

    @staticmethod
    def _estimate_archive_bytes(datadir: Path, total_bytes: int) -> int:
        """Samples real bytes through gzip rather than assuming a ratio: InnoDB pages and
        bookkeeping files compress very differently, and which dominates is a property of the
        actual data on this host, not something safe to guess.
        """
        compressor = zlib.compressobj()
        sampled_in = 0
        sampled_out = 0
        for path in datadir.rglob("*"):
            if sampled_in >= ARCHIVE_SAMPLE_BYTES or not path.is_file():
                continue
            try:
                with path.open("rb") as fh:
                    chunk = fh.read(min(1024 * 1024, ARCHIVE_SAMPLE_BYTES - sampled_in))
                    while chunk:
                        sampled_out += len(compressor.compress(chunk))
                        sampled_in += len(chunk)
                        if sampled_in >= ARCHIVE_SAMPLE_BYTES:
                            break
                        chunk = fh.read(min(1024 * 1024, ARCHIVE_SAMPLE_BYTES - sampled_in))
            except OSError:
                continue
        sampled_out += len(compressor.flush())
        if sampled_in == 0:
            return total_bytes
        return int(total_bytes * (sampled_out / sampled_in))

    @staticmethod
    def _run_with_disk_watch(cmd: list[str], watch_path: Path) -> None:
        """Runs `cmd`, polling free space at `watch_path`; kills it and raises if free space
        drops below the floor. The engine is confirmed stopped before this ever runs (the
        caller's job, not this function's), so there is no live connection for a kill to race.
        """
        # Popen, not the shared run_command_with_exit_code helper: free space must be polled
        # WHILE this runs, which a blocking wrapper cannot do. `cmd` is always one of the two
        # fixed cp/tar templates built by the caller, never operator input.
        process = subprocess.Popen(cmd)  # noqa: S603
        try:
            while process.poll() is None:
                if shutil.disk_usage(watch_path).free < DISK_SAFETY_FLOOR_BYTES:
                    process.kill()
                    process.wait()
                    raise FrappeManagerException(
                        f"Aborted the pre-upgrade backup: free space at {watch_path} dropped below the "
                        f"{format_size(DISK_SAFETY_FLOOR_BYTES)} safety floor while writing. The engine "
                        "is stopped for this copy and its datadir is untouched; free up space and re-run "
                        "(the migration's own rollback already restarts the engine on the old image), or "
                        "pass --skip-db-backup."
                    )
                time.sleep(2)
        finally:
            if process.poll() is None:
                process.terminate()
        if process.returncode != 0:
            raise FrappeManagerException(f"Command failed (exit {process.returncode}): {' '.join(cmd)}")

    def _copy_datadir_with_disk_gate(self, datadir: Path) -> dict:
        """Caller's job to confirm the engine is stopped first (`_backup_global_db_before_upgrade`
        does, via `_confirm_global_db_stopped`): nothing here checks again, and nothing here
        needs a lock -- a stopped engine has no writer, live or backlogged, left to race.
        """
        session_dir = self.backup_manager.backup_dir
        decision = self._choose_disk_tier(datadir, session_dir)

        if decision["tier"] == "copy":
            dest = session_dir / "mariadb-datadir"
            dest.mkdir(parents=True, exist_ok=True)
            cmd = ["cp", "-a"]
            if decision["reflink"]:
                cmd.append("--reflink=auto")
            cmd += [f"{datadir}/.", str(dest)]
            self._run_with_disk_watch(cmd, session_dir)
        else:
            dest = session_dir / "mariadb-datadir.tar.gz"
            self._run_with_disk_watch(
                ["tar", "-czf", str(dest), "-C", str(datadir.parent), datadir.name], session_dir
            )

        if decision["tier"] == "copy":
            self._verify_datadir_copy(datadir, dest)
            return {"tier": "copy", "path": dest, "total_bytes": decision["total_bytes"]}
        return {
            "tier": "archive",
            "path": dest,
            "total_bytes": decision["total_bytes"],
            "estimated_archive_bytes": decision["estimated_archive_bytes"],
        }

    def _verify_datadir_copy(self, src: Path, dest: Path) -> None:
        """Per-file sizes, from ONE walk of each side.

        The engine is confirmed stopped before this ever runs, so the copy is already consistent
        across files by construction -- nothing was writing to ANY of them. What this catches
        instead is the copy MECHANISM going wrong (disk exhaustion, a killed `cp`, a crash
        mid-write). A file count and an aggregate byte total cannot see that on their own, since
        a file short by exactly as much as another is long still totals right; per-file size can,
        and it subsumes both, so neither is computed any more. That matters for more than
        tidiness: this ran four unbounded walks of a GB-scale InnoDB tree back to back -- the
        tier decision's, a re-measure after the copy, a file count on each side, then a per-file
        stat pass -- under ONE checklist row, so an operator watched a single step sit silent for
        minutes on exactly the hosts where migrations are slowest.

        The 1024-byte floor is cheap defense in depth, not a second independent signal -- it
        cannot fire before the exact-size check already would, but it costs nothing and it
        accepts every legal `.ibd` shape rather than assuming one. A whole-page (16384-byte)
        version of this rule once raised on a complete, correctly-copied ROW_FORMAT=COMPRESSED
        tablespace (KEY_BLOCK_SIZE sizes its zip pages down to 1 KB), and fmx does not control
        the engine's page size either -- the conf tree is an editable bind mount, and a restored
        foreign datadir keeps whatever page size it was initialised with (4K-64K). 1024 bytes is
        the smallest unit any legal shape still divides evenly.
        """
        self.output.change_head("Reading the datadir to verify its backup")
        src_sizes = {p.relative_to(src): p.stat().st_size for p in src.rglob("*") if p.is_file()}
        self.output.change_head("Comparing the backup against the datadir, file by file")
        dest_sizes = {p.relative_to(dest): p.stat().st_size for p in dest.rglob("*") if p.is_file()}

        for rel, src_size in src_sizes.items():
            if rel not in dest_sizes:
                raise FrappeManagerException(
                    f"The pre-upgrade datadir copy at {dest} does not match its source: {rel} is "
                    f"missing, present in the source at {format_size(src_size)}. Refusing to "
                    "upgrade on an unverified backup."
                )
        extra = next((rel for rel in dest_sizes if rel not in src_sizes), None)
        if extra is not None:
            raise FrappeManagerException(
                f"The pre-upgrade datadir copy at {dest} does not match its source: {extra} is in "
                "the copy and not in the datadir. Refusing to upgrade on an unverified backup."
            )
        src_stamp = next((name for name in UPGRADE_INFO_FILENAMES if Path(name) in src_sizes), None)
        if src_stamp is not None and Path(src_stamp) not in dest_sizes:
            raise FrappeManagerException(
                f"The pre-upgrade datadir copy at {dest} is missing {src_stamp}, present in "
                "the source. Refusing to upgrade on an unverified backup."
            )

        for rel, src_size in src_sizes.items():
            dest_size = dest_sizes[rel]
            if dest_size != src_size:
                raise FrappeManagerException(
                    f"The pre-upgrade datadir copy at {dest} has {rel} at {format_size(dest_size)}, "
                    f"the source has it at {format_size(src_size)}. Refusing to upgrade on an "
                    "unverified backup."
                )
            if rel.suffix == ".ibd" and dest_size % INNODB_MIN_BLOCK_SIZE_BYTES != 0:
                raise FrappeManagerException(
                    f"The pre-upgrade datadir copy at {dest} has {rel} at {format_size(dest_size)}, not "
                    f"a whole number of {INNODB_MIN_BLOCK_SIZE_BYTES}-byte blocks -- caught mid-write "
                    "by the copy. Refusing to upgrade on an unverified backup."
                )

    def _choose_volume_disk_tier(self, volume: str, session_dir: Path) -> dict:
        """Named-volume counterpart of `_choose_disk_tier`: same two tiers and floor, but no
        reflink discount -- a volume-to-volume `cp -a` crosses two separate mount points inside
        the alpine helper container, never the same inode table a reflink needs.
        """
        total_bytes = self._volume_total_bytes(volume)
        session_dir.mkdir(parents=True, exist_ok=True)
        # The archive lands on session_dir, a REAL host path (fmx itself runs on the host, so
        # shutil.disk_usage here sees the same disk the written bytes land on, including
        # through virtiofs on macOS). The full copy lands in a brand new docker volume instead,
        # which is NOT on that disk on a mac -- it is inside the Docker Desktop VM -- so its
        # free space has to come from `_volume_free_bytes`, which asks a container, not the
        # host, the same trap `_volume_total_bytes` already has to dodge.
        archive_free_bytes = shutil.disk_usage(session_dir).free
        copy_free_bytes = self._volume_free_bytes()

        copy_floor = total_bytes + DISK_SAFETY_FLOOR_BYTES
        if copy_free_bytes >= copy_floor:
            return {
                "tier": "copy",
                "total_bytes": total_bytes,
                "free_bytes": copy_free_bytes,
                "take_bytes": copy_floor,
            }

        estimated_archive_bytes = self._estimate_volume_archive_bytes(volume, total_bytes)
        if archive_free_bytes >= estimated_archive_bytes + DISK_SAFETY_FLOOR_BYTES:
            return {
                "tier": "archive",
                "total_bytes": total_bytes,
                "free_bytes": archive_free_bytes,
                "estimated_archive_bytes": estimated_archive_bytes,
                "take_bytes": estimated_archive_bytes + DISK_SAFETY_FLOOR_BYTES,
            }

        raise FrappeManagerException(
            "Not enough disk space to safely take the stopped-engine pre-upgrade copy: the "
            f"volume {volume} holds {format_size(total_bytes)}, an archive would be "
            f"about {format_size(estimated_archive_bytes)} at {session_dir} ({format_size(archive_free_bytes)} "
            f"free there), and a full copy would need {format_size(copy_free_bytes)} free where docker "
            "keeps its volumes. Free up space, or accept an upgrade with no way back by "
            "re-running with --skip-db-backup."
        )

    @staticmethod
    def _volume_total_bytes(volume: str) -> int:
        """`du` run INSIDE a container against the volume: on macOS the volume lives in the
        Docker Desktop VM, a disk this (host) process cannot `os.stat` its way into at all, so
        there is no host path here the way there is for a bind-mounted datadir.
        """
        output = run_command_with_exit_code(
            ["docker", "run", "--rm", "-v", f"{volume}:/data:ro", "alpine:3", "du", "-sb", "/data"],
            stream=False,
        )
        return int("\n".join(output.stdout).split()[0])  # type: ignore[union-attr]

    @staticmethod
    def _volume_free_bytes() -> int:
        """Free space where a NEW docker volume would actually land, read from inside a
        throwaway probe volume's own container rather than guessed from any host path -- the
        same VM-disk trap `_volume_total_bytes` dodges, here for the copy tier's destination.
        """
        probe_volume = f"fm-volume-probe-{os.getpid()}"
        try:
            output = run_command_with_exit_code(
                ["docker", "run", "--rm", "-v", f"{probe_volume}:/data", "alpine:3", "df", "-Pk", "/data"],
                stream=False,
                timeout=VOLUME_FREE_BYTES_PROBE_EXEC_TIMEOUT_SECONDS,
            )
        finally:
            with contextlib.suppress(Exception):
                run_command_with_exit_code(
                    ["docker", "volume", "rm", probe_volume],
                    stream=False,
                    timeout=VOLUME_FREE_BYTES_PROBE_EXEC_TIMEOUT_SECONDS,
                )
        # "\n", never "": stdout arrives as a LIST of lines, and joining them without a
        # separator welds df's header onto its data row, so the fourth field is the word
        # "Available" rather than a number. Unit tests mock this call and cannot see it.
        available_kb = int("\n".join(output.stdout).strip().splitlines()[-1].split()[3])  # type: ignore[union-attr]
        return available_kb * 1024

    @staticmethod
    def _estimate_volume_archive_bytes(volume: str, total_bytes: int) -> int:
        """Same sampled-through-gzip approach as `_estimate_archive_bytes`, run inside a
        container over a tar stream instead of python-side `rglob`, since the volume's files
        are not reachable from the host process at all on a mac.
        """
        sample_cmd = f"tar -cf - -C /data . 2>/dev/null | head -c {ARCHIVE_SAMPLE_BYTES} | gzip -c | wc -c"
        output = run_command_with_exit_code(
            ["docker", "run", "--rm", "-v", f"{volume}:/data:ro", "alpine:3", "sh", "-c", sample_cmd],
            stream=False,
        )
        sampled_out = int("".join(output.stdout).strip() or "0")  # type: ignore[union-attr]
        if sampled_out == 0 or total_bytes == 0:
            return total_bytes
        return int(total_bytes * (sampled_out / ARCHIVE_SAMPLE_BYTES))

    def _run_container_with_disk_watch(self, *, volume: list[str], command: str, watch_free_bytes) -> None:
        """Volume equivalent of `_run_with_disk_watch`: the write runs inside a NAMED container
        so a floor breach can `docker kill` it directly. Killing the local `docker run` client
        instead (as the bind-mount watch kills its local `cp`/`tar`) would not stop the write:
        SIGKILL cannot be caught to relay to the container, which has no attached terminal to
        forward a gentler signal through either.
        """
        name = f"fm-volume-backup-{os.getpid()}"
        cmd = ["docker", "run", "--rm", "--name", name]
        for mount in volume:
            cmd += ["-v", mount]
        cmd += ["alpine:3", "sh", "-c", command]
        process = subprocess.Popen(cmd)  # noqa: S603
        try:
            while process.poll() is None:
                if watch_free_bytes() < DISK_SAFETY_FLOOR_BYTES:
                    run_command_with_exit_code(["docker", "kill", name], stream=False, expected_failure=True)
                    process.wait()
                    raise FrappeManagerException(
                        "Aborted the pre-upgrade volume backup: free space dropped below the "
                        f"{format_size(DISK_SAFETY_FLOOR_BYTES)} safety floor while writing. The engine "
                        "is stopped for this copy and its volume is untouched; free up space and re-run "
                        "(the migration's own rollback already restarts the engine on the old image), or "
                        "pass --skip-db-backup."
                    )
                time.sleep(2)
        finally:
            if process.poll() is None:
                run_command_with_exit_code(["docker", "kill", name], stream=False, expected_failure=True)
                process.wait()
        if process.returncode != 0:
            raise FrappeManagerException(f"Volume backup command failed (exit {process.returncode}): {command}")

    def _copy_volume_with_disk_gate(self, volume: str) -> dict:
        """Caller's job to confirm the engine is stopped first (`_backup_global_db_before_upgrade`
        does, via `_confirm_global_db_stopped`): nothing here checks again, and nothing here
        needs a lock -- a stopped engine has no writer, live or backlogged, left to race.
        """
        session_dir = self.backup_manager.backup_dir
        session_dir.mkdir(parents=True, exist_ok=True)
        decision = self._choose_volume_disk_tier(volume, session_dir)

        if decision["tier"] == "copy":
            backup_volume = f"{volume}-pre-upgrade-{self.backup_manager.migration_timestamp}"
            self._run_container_with_disk_watch(
                volume=[f"{volume}:/from:ro", f"{backup_volume}:/to"],
                command="cp -a /from/. /to/",
                watch_free_bytes=self._volume_free_bytes,
            )
        else:
            dest = session_dir / "mariadb-volume.tar.gz"
            self._run_container_with_disk_watch(
                volume=[f"{volume}:/data:ro", f"{session_dir}:/backup"],
                command=f"tar -czf /backup/{dest.name} -C /data .",
                watch_free_bytes=lambda: shutil.disk_usage(session_dir).free,
            )

        if decision["tier"] == "copy":
            self._verify_volume_copy(volume, backup_volume)
            return {"tier": "copy", "volume": backup_volume, "total_bytes": decision["total_bytes"]}
        return {
            "tier": "archive",
            "path": dest,
            "total_bytes": decision["total_bytes"],
            "estimated_archive_bytes": decision["estimated_archive_bytes"],
        }

    @staticmethod
    def _verify_volume_copy(src_volume: str, dest_volume: str) -> None:
        """Per-file listing from BOTH volumes, compared inside one throwaway container. Volumes
        are not reachable from the host process at all on a mac, so there is no rglob/stat to
        fall back on the way `_verify_datadir_copy` has for a bind-mounted datadir.

        Deliberately NOT gated on an aggregate `du` total first: `du` counts each DIRECTORY's
        own inode size, which depends on the order entries were written, not on what the
        directory holds. `cp -a` rebuilds directories in its own order, so a byte-perfect copy
        legitimately measures bigger -- measured on a real upgrade, 61,440 bytes across one
        site's schema directory, which refused a correct backup and rolled the migration back.
        The per-file comparison is the check that actually holds; the total never added a
        signal it does not already carry.
        """
        diff = MigrationV100._volume_file_diff(src_volume, dest_volume)
        if diff:
            raise FrappeManagerException(
                f"The pre-upgrade volume copy {dest_volume} does not match its source {src_volume} "
                f"per file:\n{diff}\nRefusing to upgrade on an unverified backup."
            )

    @staticmethod
    def _volume_file_diff(src_volume: str, dest_volume: str) -> str:
        """Empty string means the two volumes' file listings (path + byte size) matched;
        anything else is `diff`'s own output naming what didn't. `-printf`/`stat` formats vary
        across busybox builds, so the listing is built from `find`, `sort` and `wc -c` alone --
        the one subset every alpine image is guaranteed to carry.

        `diff` exits 1 on a difference, and the runner raises on ANY nonzero exit -- its
        `expected_failure` only governs how the attempt is logged. So the mismatch, the one
        answer this function exists to return, arrives as a DockerException: unhandled, a
        genuinely short copy reported a raw `docker run ... failed` instead of naming the file
        (measured on a host against two real volumes). It was unreachable while an aggregate
        total refused first; it is the whole check now.
        """
        script = (
            "cd /from && find . -type f | sort | while read -r f; do "
            "printf '%s %s\\n' \"$(wc -c < \"$f\")\" \"$f\"; done > /tmp/from.txt && "
            "cd /to && find . -type f | sort | while read -r f; do "
            "printf '%s %s\\n' \"$(wc -c < \"$f\")\" \"$f\"; done > /tmp/to.txt && "
            "diff /tmp/from.txt /tmp/to.txt"
        )
        command = [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{src_volume}:/from:ro",
            "-v",
            f"{dest_volume}:/to:ro",
            "alpine:3",
            "sh",
            "-c",
            script,
        ]
        try:
            output = run_command_with_exit_code(command, stream=False, expected_failure=True)
        except DockerException as e:
            lines = list(getattr(e.output, "stdout", None) or []) or list(getattr(e.output, "combined", None) or [])
            return "\n".join(lines) or "the two volumes could not be compared"
        return "" if output.exit_code == 0 else "\n".join(output.stdout)  # type: ignore[union-attr]

    @staticmethod
    def _volume_copy(source_volume: str, dest_volume: str, *, source_mode: str = "ro") -> None:
        """`cp -a` between two docker volumes through a throwaway alpine container -- the same
        primitive `_copy_data_volume` uses for the rename's own copy, reused here for the
        rollback ladder's park/restore steps. The destination volume is created by the mount
        itself if it does not already exist.
        """
        run_command_with_exit_code(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{source_volume}:/from:{source_mode}",
                "-v",
                f"{dest_volume}:/to",
                "alpine:3",
                "sh",
                "-c",
                "cp -a /from/. /to/",
            ],
            stream=False,
        )

    @staticmethod
    def _volume_clear(volume: str) -> None:
        """Empties a volume's contents without removing the volume object: `docker volume rm`
        refuses while the engine's (stopped but not removed) container still references it, and
        clearing in place is what lets the compose service's existing mount keep working under
        the same name with no file rewrite, exactly like `park_directory` leaving the bind-mount
        path itself untouched for the next engine to write into.
        """
        run_command_with_exit_code(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{volume}:/data",
                "alpine:3",
                "sh",
                "-c",
                "rm -rf /data/..?* /data/.[!.]* /data/* 2>/dev/null; true",
            ],
            stream=False,
        )

    @staticmethod
    def _restore_volume_backup(backup: dict, volume: str) -> None:
        """Puts the pre-upgrade copy/archive into the (already emptied) live volume. Always a
        COPY out of the backup, mirroring `_restore_datadir_backup`: the session's own backup
        volume/archive must survive in case this exact restore turns out wrong and the ladder
        falls back further.
        """
        if backup["tier"] == "copy":
            MigrationV100._volume_copy(backup["volume"], volume, source_mode="ro")
        else:
            run_command_with_exit_code(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-v",
                    f"{backup['path'].parent}:/backup:ro",
                    "-v",
                    f"{volume}:/data",
                    "alpine:3",
                    "sh",
                    "-c",
                    f"tar -xzf /backup/{backup['path'].name} -C /data",
                ],
                stream=False,
            )

    def _engine_state_snapshot(self, database_manager: MariaDBManager) -> dict:
        """Database list, and each one's tables and row counts: the rollback's health record.
        Excludes ENGINE_SYSTEM_SCHEMAS, which legitimately differ in content across a
        major-version upgrade even when no bench database changed.

        `table_rows` is read straight from `information_schema.tables`, which MariaDB documents
        as an ESTIMATE for InnoDB (refreshed by ANALYZE, a background sampling pass, or just
        drift since the last one) -- not a `SELECT COUNT(*)`, which would be exact but a full
        table scan per table, too expensive to run here unconditionally. A comparison against
        this record is therefore a sanity check on the database/table list and roughly how much
        data each holds, never a byte-for-byte guarantee that the restored engine holds exactly
        what the original did; callers that report a match must say "estimated row counts
        match", not "verified".

        A table whose statistics were never gathered (just created, or never ANALYZEd) reports
        `table_rows` as SQL NULL, which MariaDB's client prints literally as the string "NULL" --
        recorded here as `None`, never coerced to 0. A genuinely empty table and "nobody has
        counted yet" are different facts, and the comparison this record exists for
        (`_engine_state_snapshot(restored) == pre_upgrade_record`) must tell them apart: folding
        NULL into 0 would let a restore that actually gained or lost rows in an unanalyzed table
        read back as an exact match.
        """
        databases = sorted(db for db in database_manager.get_all_databases() if db not in ENGINE_SYSTEM_SCHEMAS)
        system_list = ",".join(f'"{schema}"' for schema in sorted(ENGINE_SYSTEM_SCHEMAS))
        query = f"'SELECT table_schema, table_name, table_rows FROM information_schema.tables WHERE table_schema NOT IN ({system_list});'"  # noqa: S608 -- system_list is ENGINE_SYSTEM_SCHEMAS, a fixed frozenset, never operator input
        output = database_manager.db_run_query(query, capture_output=True)
        tables: dict[str, dict[str, int | None]] = {db: {} for db in databases}
        for line in output.stdout:  # type: ignore[union-attr]
            schema, table, rows = line.split("\t")
            tables.setdefault(schema, {})[table] = None if rows == "NULL" else int(rows)
        return {"databases": databases, "tables": tables}

    def _write_pre_upgrade_record(self) -> dict | None:
        """Persists the snapshot `_upgrade_global_db_engine` takes from the still-running
        engine, immediately before stopping it for the pre-upgrade copy -- rather than
        querying again here, which would run against a datadir/volume the copy has since taken
        cold, or (worse) after the engine is back up and benches writing again. None when the
        run never reached that point at all (no engine, already upgraded, --skip-db-backup, or
        neither a datadir nor a volume could be identified) -- there is nothing to compare a
        restore against in that case either.
        """
        snapshot = getattr(self, "_pre_upgrade_record", None)
        if snapshot is None:
            return None
        record_path = (
            self.backup_manager.backup_dir / f"pre-upgrade-db-state-{self.backup_manager.migration_timestamp}.json"
        )
        record_path.parent.mkdir(parents=True, exist_ok=True)
        record_path.write_text(json.dumps(snapshot, indent=1, sort_keys=True))
        return snapshot

    @step(
        area="database",
        order=3,
        does="back up the shared database, then move its engine to the pinned tag",
        cost="one-way",
        changes="the shared database engine",
        irreversible=True,
        keeps="a backup of the data directory",
        undo="restore that backup and check the database answers",
        stops_benches=True,
        facts="_engine_plan_facts",
    )
    def _upgrade_global_db_engine(self):
        """Move global-db onto the engine tag frappe tests against.

        New installs get it straight from the services template. Existing ones are only ever
        moved here, deliberately and once, because an InnoDB datadir upgrade cannot be undone:
        a rollback needs the pre-upgrade copy/archive and dump this step takes first. A direct
        10.6 to 11.x jump is supported for a single node (the one-major-at-a-time rule applies
        to rolling Galera upgrades), and the engine's own MARIADB_AUTO_UPGRADE handles the
        system tables on first boot.
        """
        engine = self._global_db_engine()
        if engine is None:
            self.logger.debug("[_upgrade_global_db_engine] no global-db to upgrade, skipping")
            return

        compose_file_manager = self.services_manager.compose_file_manager
        current_image = str(engine["image"])
        target_image = upstream_images()["mariadb"]

        if self._engine_already_upgraded(engine, target_image):
            self.logger.debug(f"[_upgrade_global_db_engine] already on {target_image}")
            return

        # `_engine_already_upgraded` above only matches when the IMAGE already names the
        # target too, so it says nothing about the opposite, more dangerous mismatch: the
        # datadir/volume's own stamp already AHEAD of whatever image is currently configured
        # (a halted upgrade that advanced the data but not the compose file, a restore that
        # replaced the files but not the volume, external interference). Starting the
        # currently-configured (older) image against that data is not a retryable hiccup --
        # the engine's storage format genuinely cannot read it ("Unsupported redo log
        # format") and it will crash-loop forever, surfacing later as an opaque "Failed to
        # get list of all databases" instead of the real cause. Caught here, before anything
        # touches the live engine, rather than discovered by a doomed start attempt.
        current_version = _major_minor(current_image.split("@", 1)[0])
        data_version = self._datadir_version_stamp(engine)
        if current_version is not None and data_version is not None and data_version > current_version:
            where = self._global_db_datadir(engine) or self._global_db_volume(engine)
            raise FrappeManagerException(
                f"global-db's data is already on MariaDB {data_version[0]}.{data_version[1]}, newer than "
                f"its currently configured image ({current_image}). Starting that image against this "
                f"data will crash with \"Unsupported redo log format\", not merely fail to upgrade. "
                f"{where} needs to be restored from a pre-upgrade backup, or the compose image needs "
                "to be advanced to match, before this engine can run. Refusing to start it."
            )

        self.output.info(f"Upgrading global database engine: {current_image} -> {target_image}")

        database_manager = MariaDBManager(
            DatabaseServerServiceInfo.import_from_compose_file("global-db", compose_file_manager),
            compose_file_manager,
            self.services_manager.docker,
            output_handler=self.output,
        )

        # --skip-backup / --skip-db-backup on `fm services migrate` skips the pre-upgrade copy AND
        # this dump: both are backups of the same one-way move, and the flag is the operator's one
        # "do not keep a copy of my data" switch. It bypasses the shared backup chokepoints
        # (BackupManager.backup, bench_db_backup), hence the local guard here too.
        skip_dump = bool(self.migration_executor) and (
            self.migration_executor.skip_backup or self.migration_executor.skip_db_backup
        )

        datadir = self._global_db_datadir(engine)
        volume = self._global_db_volume(engine) if datadir is None else None

        if skip_dump:
            dump_path = None
            pre_upgrade_record = None
            self.output.warning(
                "Skipping the pre-upgrade datadir/volume copy and whole-engine dump: the datadir "
                "upgrade is one-way and these are the only route back. Proceeding WITHOUT a rollback path."
            )
        else:
            # Both need the engine RUNNING: the dump is a logical client-side backup, and this
            # snapshot is a SQL query against information_schema. The pre-upgrade datadir/volume
            # copy itself does NOT -- it is taken cold, after the stop below -- which is why it
            # is the one piece of "before anything touches the live engine" that now runs AFTER
            # the stop, deliberately: see `_backup_global_db_before_upgrade`'s own docstring for
            # why a copy taken hot cannot be trusted even under a read lock.
            # Started here if it is down, rather than refused: this step stops the engine itself
            # a few lines below and starts it again on the new image, so "it was already stopped"
            # is not a state the operator has to repair first. A host restored from a backup
            # commonly arrives with nothing running, and that used to surface as "Failed to get
            # list of all databases" from the snapshot query (measured on a real 0.19.0 upgrade).
            # The bench-side rule is the opposite and stays that way: `_apply_bench_compose_drift`
            # only names services already up, because starting a bench somebody switched off is a
            # decision about their host. The shared engine is this step's own subject.
            if not self.services_manager.compose.is_service_running("global-db"):
                self.output.change_head("Starting global-db, which this upgrade reads before it replaces")
                self._up_resolving_loaded_images(services=["global-db"], detach=True)
                database_manager.wait_till_db_start()

            self._pre_upgrade_record = self._engine_state_snapshot(database_manager)
            pre_upgrade_record = self._write_pre_upgrade_record()
            dump_path = self._dump_whole_engine(database_manager, current_image)

        # Recorded before the stop below, not after the pre-upgrade copy that now follows it:
        # `undo_services_migrate` reads `_engine_rollback_state is not None` alone to decide
        # whether the live container was ever actually stopped and needs restarting on a
        # failure -- true the moment the stop below succeeds, regardless of whether the copy
        # that follows it does too. `datadir_backup`/`volume_backup` start None and are filled
        # in once that copy succeeds.
        self._engine_rollback_state = _EngineUpgradeRollbackState(
            datadir=datadir,
            datadir_backup=None,
            volume=volume,
            volume_backup=None,
            pre_upgrade_record=pre_upgrade_record,
            dump_path=dump_path,
            old_image=current_image,
        )

        # A version change is only safe from a clean shutdown; crash recovery across
        # engine versions is not supported. compose stop sends SIGTERM, which is what
        # the server treats as a graceful shutdown request.
        with spinner(self.output, "Stopping global-db for the engine upgrade"):  # type: ignore[arg-type]
            self.services_manager.compose.stop(
                services=["global-db"], timeout=120, exec_timeout=ENGINE_STOP_EXEC_TIMEOUT_SECONDS
            )
        self._confirm_global_db_stopped(compose_file_manager)

        # The pre-upgrade copy itself: taken HERE, with the engine confirmed down and the
        # compose file still naming the OLD image -- cold, not a race against InnoDB's own
        # purge/page-cleaner backlog the way a hot copy under a read lock still was (measured:
        # the backlog keeps rewriting already-allocated pages, and the redo log keeps climbing,
        # for as long as it takes to drain, lock held or not). Costs no extra downtime: the
        # stop above is the same one the image swap below needs regardless.
        if not skip_dump:
            self._backup_global_db_before_upgrade()
            self._engine_rollback_state.datadir_backup = self._pre_upgrade_datadir_backup
            self._engine_rollback_state.volume_backup = self._pre_upgrade_volume_backup

        rewrite_global_db_service(engine, image=target_image)

        compose_file_manager.write_to_file()

        # Past this point the new binary is pointed at the datadir/volume: a failure from here
        # on is a genuine mid-cutover failure the full ladder must undo. Anything that raised
        # before this line (the disk gate above, the version-stamp check, a busy-bench refusal
        # upstream) never got here, so the datadir/volume is still the untouched pre-upgrade one.
        self._engine_rollback_state.new_image_started = True
        with spinner(self.output, f"Starting global-db on {target_image}"):  # type: ignore[arg-type]
            self._up_resolving_loaded_images(services=["global-db"], force_recreate=True, detach=True)
            database_manager.wait_till_db_start()

        self.output.effect(f"Global database engine is now {target_image}")
        if dump_path is not None:
            self.output.effect(f"Pre-upgrade dump of every database kept at {dump_path}")
        if self._engine_rollback_state.datadir_backup is not None:
            self.output.effect(f"Pre-upgrade datadir backup kept at {self._engine_rollback_state.datadir_backup['path']}")
        if self._engine_rollback_state.volume_backup is not None:
            backup = self._engine_rollback_state.volume_backup
            location = backup["volume"] if backup["tier"] == "copy" else backup["path"]
            self.output.effect(f"Pre-upgrade volume backup kept at {location}")
        self.output.info(
            f"{target_image} is the engine frappe v16 tests against. Benches still on frappe v15 will print a "
            "MariaDB version warning when creating or restoring a site, because v15 is tested on 10.6 and warns from "
            "10.9 up. Nothing else changes for them, and a v15 bench that needs an older engine can be pointed at its "
            "own database server instead of the shared one.",
        )

    def _image_present_locally(self, image: str) -> bool:
        """`stock_image_present`-based, not a raw `docker image inspect`: a digest-pinned
        reference that was `docker load`ed rather than pulled has its RepoDigests dropped, so
        inspecting the digest half directly misreads present content as absent. The paired tag
        the load kept is the same daemon-local evidence a pull would have left, and is the one
        other callers (prefetch, `fmx start`, `self update-images --check`) already accept too.
        """
        ref = ImageRef.parse(image)
        info = {"image": image, "name": ref.name, "tag": ref.tag, "digest": ref.digest}
        return stock_image_present(self.services_manager.docker, info)

    def _up_resolving_loaded_images(self, services: list[str] | None = None, **up_kwargs) -> None:
        """`compose up`, with every declared image made locally resolvable first -- `pull=
        "missing"` cannot be trusted to do that itself. A digest-pinned reference `docker load`
        only LOADED (never pulled) has its RepoDigests dropped, and compose resolves a service's
        image the same way `docker image inspect` does: confirmed empirically, `--pull missing`
        silently re-pulls it from the registry, and `--pull never` refuses the container outright
        with "No such image" -- neither falls back to the paired tag the way `stock_image_present`
        does, even though the exact bytes are already local under that tag.

        Each service's declared image is resolved here instead: genuinely absent ones (resolvable
        by neither the pin nor its tag) are pulled explicitly, exactly as every other site this
        defect family already fixed does; loaded-not-pulled ones are pointed at their paired tag
        just for this `up`, which Docker CAN resolve purely locally. `pull="never"` is then always
        safe, since nothing declared is still unresolvable. Swapped services are pointed straight
        back at their pinned reference once `up` returns (or raises): the compose file's own
        declared state must never drift from the pin, or `_engine_already_upgraded`'s exact
        string compare (and every drift check that reads this file) stops matching reality.

        `loaded_image_tag` decides which services are "loaded-not-pulled": a paired tag with
        RepoDigests that disagree with the pin is a STALE pull, not a load, and goes to the
        pull branch below instead of the substitution one (M18 -- substituting it would start
        the container on older bytes with no error). Mirrors
        `ServicesManager._up_resolving_loaded_images` -- same bug, but that class cannot share
        attributes with this one.
        """
        compose_file_manager = self.services_manager.compose_file_manager
        docker = self.services_manager.docker
        all_images = compose_file_manager.get_all_images()

        # `services=[]` (empty list) is compose's own "bring up everything whose profile is
        # active" -- a disabled-profile service (postgres until a postgres site exists) is
        # never started either way, so resolving or pulling its image here would impose a
        # registry dependency `up` itself would never have needed. An explicit `services` list
        # narrows the same way, to just what this call actually targets.
        targets = services if services else [
            name for name in all_images if not compose_file_manager.is_service_profile_disabled(name)
        ]

        missing: list[str] = []
        substitute: dict[str, dict] = {}
        for service in targets:
            info = all_images[service]
            if docker.image_exists(info["image"]):
                continue
            tag = loaded_image_tag(docker, info)
            if tag is not None:
                substitute[service] = {"name": info["name"], "tag": tag}
            else:
                missing.append(service)

        if missing:
            # Streamed like every other pull: the shared services are the first thing an
            # upgrade fetches, and a captured pull showed nothing while it ran.
            self.services_manager.compose.pull(services=missing)

        if substitute:
            compose_file_manager.set_all_images(substitute)
            compose_file_manager.write_to_file()
        try:
            self.services_manager.compose.up(services=services or [], pull="never", **up_kwargs)
        finally:
            if substitute:
                compose_file_manager.set_all_images({service: all_images[service] for service in substitute})
                compose_file_manager.write_to_file()

    @staticmethod
    def _innodb_log_file_size_bytes(database_manager: MariaDBManager) -> int:
        """Read off the LIVE engine rather than assumed: an operator may have tuned this, and
        the engine a restore brings back writes up to whatever it is actually configured
        with, not whatever fmx's own default happens to be.
        """
        output = database_manager.db_run_query("'SHOW VARIABLES LIKE \"innodb_log_file_size\";'", capture_output=True)
        for line in output.stdout:  # type: ignore[union-attr]
            name, _, value = line.partition("\t")
            if name == "innodb_log_file_size":
                return int(value)
        raise FrappeManagerException("innodb_log_file_size not reported by the live engine")

    def _restore_headroom_inputs(self, target_image: str) -> tuple[bool, int]:
        """The two restore-headroom inputs the disk-tier decision alone cannot answer: whether
        `target_image` still needs pulling, and how large the engine's own redo log is
        actually configured to grow. The second needs the CURRENT engine up to ask it -- checked
        explicitly rather than let a doomed query discover it: a stopped global-db has no running
        replica to resolve its own compose DNS name, so `docker compose run`'s fallback (the path
        `_compose_exec_or_run` takes for a service `_is_service_running` already says is down)
        fails on "Unknown server host", a confusing proxy for the real, nameable cause. Either
        input can still legitimately fail for other reasons (a malformed reference refuses
        `inspect` outright); callers degrade the whole estimate to a named reason rather than
        show a figure built on half of it.
        """
        image_missing = not self._image_present_locally(target_image)
        compose_file_manager = self.services_manager.compose_file_manager
        if not self.services_manager.docker.compose.is_service_running("global-db"):
            raise FrappeManagerException(
                "global-db is not running right now, so the redo log size a restart would need cannot be read"
            )
        database_manager = MariaDBManager(
            DatabaseServerServiceInfo.import_from_compose_file("global-db", compose_file_manager),
            compose_file_manager,
            self.services_manager.docker,
            output_handler=self.output,
        )
        return image_missing, self._innodb_log_file_size_bytes(database_manager)

    def _restore_headroom_facts(
        self, decision: dict, target_image: str, headroom: dict | None, error: Exception | None, where: str
    ) -> list[Fact]:
        """One `disk` row: what is free, WHERE, what taking the backup costs now, and what a
        rollback would need later.

        One row rather than the three this used to print (`restore needs`, `free space`,
        `restore headroom`), which put the small number beside the big one and left the pair an
        operator actually compares -- the backup's own cost against free space -- off the card
        entirely. `where` is load-bearing on macOS: a docker volume lives inside the Docker VM,
        so its free space is NOT what `df` reports in the operator's own terminal. The
        512/redo/256 breakdown survives only in the branch where it is actionable -- the host
        that is short, which is also told how much to free.
        """
        free_bytes = decision["free_bytes"]
        take = format_size(decision["take_bytes"])
        free = f"{format_size(free_bytes)} free {where}"

        if headroom is None:
            # `str(error)`'s first line only: `_restore_headroom_inputs`'s own checks raise one
            # short sentence, but an unanticipated DockerException dump would wreck the card.
            return [
                Fact(
                    "disk",
                    f"{free} -- {take} to take the backup now; what a rollback would need could not be "
                    f"measured: {str(error).splitlines()[0]}",
                )
            ]

        needed = headroom["needed"]
        items = [
            f"{format_size(headroom['copy_floor'])} to re-extract the backup"
            if decision["tier"] != "copy"
            else f"{format_size(headroom['copy_floor'])} safety floor"
        ]
        if headroom["image_missing"]:
            items.append(f"{format_size(headroom['image_bytes'])} to pull {target_image}, not on this host yet")
        items.append(f"{format_size(headroom['redo_log_bytes'])} for the engine's own redo log")
        items.append(f"{format_size(RESTORE_HEADROOM_OTHER_BYTES)} for everything else a restart writes")
        breakdown = "; ".join(items)

        if free_bytes >= needed:
            return [
                Fact(
                    "disk",
                    f"{free} -- {take} to take the backup now, {format_size(needed)} still free when a "
                    "rollback runs",
                )
            ]

        # Freeing exactly the shortfall reaches zero spare bytes the moment the restore
        # finishes computing it -- another floor's worth on top is the difference between
        # "fits" and "fits with room to still be working when it matters".
        action_free_bytes = (needed - free_bytes) + DISK_SAFETY_FLOOR_BYTES
        return [
            Fact(
                "disk",
                f"{free}, enough to take the backup, but it cannot be safely restored on this host: a "
                f"rollback needs {format_size(needed)} free to finish ({breakdown}). Free at least "
                f"{format_size(action_free_bytes)} before relying on this backup -- enough to finish "
                "with room to work, not just enough to reach zero.",
                level="warning",
            )
        ]

    def _engine_plan_facts(self) -> list[Fact] | None:
        """Read-only twin of `_upgrade_global_db_engine`'s own "would I run" check: the same
        two early returns (no global-db, already upgraded) decide whether the database block
        appears at all, and the same disk-tier gate decides which tier a real run would pick --
        called against CLI_DIR itself rather than a fresh backup session directory, since
        CLI_DIR already exists (its `mkdir(exist_ok=True)` is a no-op) and the gate's reflink
        probe writes one file and deletes it in a `finally`, so a dry run leaves nothing behind.
        """
        if getattr(self, "services_manager", None) is None:
            self.init()

        engine = self._global_db_engine()
        if engine is None:
            return None

        target_image = upstream_images()["mariadb"]
        if self._engine_already_upgraded(engine, target_image):
            return None

        current_label = _major_minor(str(engine["image"]).split("@", 1)[0])
        target_label = _major_minor(target_image.split("@", 1)[0])
        # Versions, never the 64-character digest fmx pins by: an operator reads "10.6 -> 11.8",
        # nobody reads a sha256.
        facts = [
            Fact(
                "engine",
                f"{current_label[0]}.{current_label[1]} -> {target_label[0]}.{target_label[1]}"
                if current_label and target_label
                else f"{engine['image']} -> {target_image}",
            )
        ]

        datadir = self._global_db_datadir(engine)
        volume = self._global_db_volume(engine) if datadir is None else None
        if datadir is None and volume is None:
            return facts

        # Mirrors `_upgrade_global_db_engine`'s own `skip_dump` gate exactly: a real run under
        # --skip-backup/--skip-db-backup never takes the datadir/volume copy or the whole-engine
        # dump this block would otherwise describe, so showing a "backup"/"location" row here
        # would name a safety net the run is not going to have. This is the one row that matters
        # instead: the flag is what makes the run irreversible, and the plan is where an
        # operator decides whether to pass it.
        if bool(self.migration_executor) and (self.migration_executor.skip_backup or self.migration_executor.skip_db_backup):
            facts.append(
                Fact(
                    "if it fails",
                    "cannot be undone -- no pre-upgrade backup is kept (--skip-db-backup)",
                )
            )
            return facts

        try:
            decision = (
                self._choose_disk_tier(datadir, CLI_DIR)
                if datadir is not None
                else self._choose_volume_disk_tier(volume, CLI_DIR)
            )
        except Exception as e:
            # Broad on purpose: a dry run must never raise (it prints the plan and exits 0),
            # so ANY measurement failure here -- not only the gate's own "no safe tier" -- is
            # reported as a fact instead of propagating.
            facts.append(
                Fact(
                    "backup",
                    "could not be measured",
                    hints=[Hint(achieves="a safe pre-upgrade backup", cost=str(e), action=None)],
                )
            )
            return facts

        # The artifact a restore would actually read, not the live datadir the gate measured
        # to pick a tier: a copy is byte-for-byte that size (measured), an archive is a
        # SAMPLED prediction of what gzip will produce -- never exact until it has actually run.
        if decision["tier"] == "copy":
            backup_size = Size(decision["total_bytes"], estimated=False)
        else:
            backup_size = Size(decision["estimated_archive_bytes"], estimated=True)
        facts.append(Fact("backup", backup_size))

        # `where` names the disk the free-space figure was READ FROM, which is not always the
        # one an operator would think to check: a volume copy lands inside the Docker VM on
        # macOS, a different number entirely from `df` in their terminal.
        if datadir is not None:
            name = "mariadb-datadir" if decision["tier"] == "copy" else "mariadb-datadir.tar.gz"
            location = str(self.backup_manager.backup_dir / name)
            where = f"on {self.backup_manager.backup_dir}'s disk"
        elif decision["tier"] == "copy":
            location = f"docker volume {volume}-pre-upgrade-{self.backup_manager.migration_timestamp}"
            where = "where docker keeps its volumes (not the host disk, on macOS)"
        else:
            location = str(self.backup_manager.backup_dir / "mariadb-volume.tar.gz")
            where = f"on {self.backup_manager.backup_dir}'s disk"
        facts.append(Fact("kept at", location))

        try:
            headroom_inputs: tuple[bool, int] | None = self._restore_headroom_inputs(target_image)
            headroom_error = None
        except Exception as e:
            headroom_inputs = None
            headroom_error = e
            # The card shows only `str(e)`'s first line (see `_restore_headroom_facts`); the
            # full traceback still lands in fm.log, for an unanticipated exception type the
            # first line alone doesn't explain.
            self.logger.exception("restore headroom could not be measured")

        headroom: dict | None = None
        if headroom_inputs is not None:
            image_missing, redo_log_bytes = headroom_inputs
            copy_floor = (
                DISK_SAFETY_FLOOR_BYTES if decision["tier"] == "copy" else decision["total_bytes"] + DISK_SAFETY_FLOOR_BYTES
            )
            image_bytes = ESTIMATED_MISSING_IMAGE_BYTES if image_missing else 0
            other_headroom = image_bytes + redo_log_bytes + RESTORE_HEADROOM_OTHER_BYTES
            headroom = {
                "needed": copy_floor + other_headroom,
                "other_headroom": other_headroom,
                "image_missing": image_missing,
                "image_bytes": image_bytes,
                "redo_log_bytes": redo_log_bytes,
                "copy_floor": copy_floor,
            }

        hints: list[Hint] = []
        if decision["tier"] == "copy":
            restore_cost = "near-instant (reflink copy)" if decision.get("reflink") else "a fast copy, not an extraction"
        else:
            restore_cost = "minutes of archive extraction"
            faster_tier_floor = (
                DISK_SAFETY_FLOOR_BYTES if decision.get("reflink") else decision["total_bytes"] + DISK_SAFETY_FLOOR_BYTES
            )
            if headroom is not None:
                hints = [
                    Hint(
                        achieves="an instant restore instead of an extraction",
                        cost=format_size(
                            max(0, faster_tier_floor + headroom["other_headroom"] - decision["free_bytes"])
                        ),
                        action=None,
                    )
                ]

        facts.append(
            Fact(
                "if it fails",
                f"restore that backup and check the database answers ({restore_cost})",
                hints=tuple(hints),
            )
        )

        facts.extend(self._restore_headroom_facts(decision, target_image, headroom, headroom_error, where))
        return facts

    def on_migration_success(self) -> None:
        """Tier one's copy is kept UNCOMPRESSED only for as long as a rollback might need it --
        the run itself, where its speed over the archive tier is the entire reason it exists.
        Once every bench and the services tier have succeeded there is no more rollback to be
        fast for, so this trades it for the archive the compressed tier would have written
        directly: ~35:1 measured, the gap between a 70 GB datadir kept per upgrade and ~2 GB.
        """
        state = getattr(self, "_engine_rollback_state", None)
        if state is None:
            return
        if state.datadir_backup is not None and state.datadir_backup.get("tier") == "copy":
            self._compress_datadir_backup(state.datadir_backup["path"], datadir=state.datadir, engine_image=state.old_image)
        if state.volume_backup is not None and state.volume_backup.get("tier") == "copy":
            self._compress_volume_backup(state.volume_backup["volume"], volume=state.volume, engine_image=state.old_image)

    def _compress_datadir_backup(self, src: Path, *, datadir: Path, engine_image: str) -> None:
        if not src.is_dir():
            return
        archive = src.with_name(f"{src.name}.tar.gz")
        # This can run for tens of minutes on a large datadir with no output of its own
        # (tarfile gives no progress callback); naming the size up front is the only signal
        # the user gets that the still-spinning head is this step and not a hang.
        restore_head = self.output.current_head
        total_bytes = dir_size(src)
        self.output.change_head(f"Compressing the {format_size(total_bytes)} datadir backup to {archive.name}")
        try:
            try:
                with tarfile.open(archive, "w:gz") as tar:
                    tar.add(src, arcname=src.name)
                if not archive.exists() or archive.stat().st_size == 0:
                    raise FrappeManagerException("the archive is missing or empty")
            except Exception as e:
                # A compression failure is a warning, never a failed migration: the migration
                # already succeeded, and the uncompressed copy left behind is still a valid
                # backup -- worse disk usage, not a worse outcome. The archive, if any, is
                # removed rather than kept half-written, so a later run never mistakes it whole.
                self.output.warning(
                    f"Could not compress the pre-upgrade datadir backup at {src} ({e}); the "
                    "uncompressed copy is left in place."
                )
                archive.unlink(missing_ok=True)
                return
            shutil.rmtree(src)
            self.output.effect(
                f"Compressed the pre-upgrade datadir backup to {archive} "
                f"({format_size(archive.stat().st_size)}) and removed {src}"
            )
            replace_with_compressed_datadir_backup(self.backup_manager.restore_manifest, src, archive, datadir, engine_image)
        finally:
            # Whatever ran before this compression step is what the user should see resume
            # under, success or failure; left unrestored, the LAST thing printed after this
            # function returns would sit under a "Compressing ..." head that is no longer true.
            if restore_head is not None:
                self.output.change_head(str(restore_head))

    def _compress_volume_backup(self, old_volume: str, *, volume: str, engine_image: str) -> None:
        session_dir = self.backup_manager.backup_dir
        session_dir.mkdir(parents=True, exist_ok=True)
        archive = session_dir / "mariadb-volume.tar.gz"
        # Kept non-streaming: `tar -czf` with no `-v` writes nothing to stdout/stderr while it
        # runs, so switching this to `stream=True` + `live_lines` would buy nothing readable --
        # the only real signal available is the size, named up front instead.
        try:
            total_bytes = self._volume_total_bytes(old_volume)
            size_note = f"the {format_size(total_bytes)} "
        except Exception:
            size_note = ""
        restore_head = self.output.current_head
        self.output.change_head(f"Compressing {size_note}volume backup to {archive.name}")
        try:
            try:
                output = run_command_with_exit_code(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "-v",
                        f"{old_volume}:/data:ro",
                        "-v",
                        f"{session_dir}:/backup",
                        "alpine:3",
                        "tar",
                        "-czf",
                        f"/backup/{archive.name}",
                        "-C",
                        "/data",
                        ".",
                    ],
                    stream=False,
                )
                if output.exit_code != 0 or not archive.exists() or archive.stat().st_size == 0:
                    raise FrappeManagerException(f"tar exited {output.exit_code}")
            except Exception as e:
                self.output.warning(
                    f"Could not compress the pre-upgrade volume backup {old_volume} ({e}); the "
                    "uncompressed volume is left in place."
                )
                archive.unlink(missing_ok=True)
                return
            # The volume cannot be un-removed; the archive's own existence/size check above is
            # what stands between this and losing both copies, so it runs ONLY after that check.
            run_command_with_exit_code(["docker", "volume", "rm", old_volume], stream=False, expected_failure=True)
            self.output.effect(
                f"Compressed the pre-upgrade volume backup to {archive} "
                f"({format_size(archive.stat().st_size)}) and removed volume {old_volume}"
            )
            replace_with_compressed_volume_backup(
                self.backup_manager.restore_manifest, old_volume, archive, volume, engine_image
            )
        finally:
            if restore_head is not None:
                self.output.change_head(str(restore_head))

    def _dump_whole_engine(self, database_manager: MariaDBManager, engine_image: str) -> Path:
        """Logical backup of the entire server, taken while the old engine still runs.

        This is the rollback path: the datadir upgrade is one way, so without this
        there is no route back to the previous engine. `engine_image` is the CURRENT
        (pre-upgrade) image: `_engine_rollback_state` does not exist yet at this call site.
        """
        # Same timestamp the migration's other backups use, so one run's artifacts
        # group together instead of drifting by a second.
        dump_name = f"global-db-all-databases-{self.backup_manager.migration_timestamp}.sql"

        container_dump_path = CONTAINER_TMP / dump_name
        host_dump_path = self.backup_manager.backup_dir / dump_name
        # `backup_dir` is created lazily, not eagerly by BackupManager's constructor, and this dump
        # writes directly into it rather than through backup() (which mkdirs its own dest parent) --
        # so the mkdir here is required, not redundant.
        host_dump_path.parent.mkdir(parents=True, exist_ok=True)

        with spinner(self.output, "Backing up every database before the engine upgrade"):  # type: ignore[arg-type]
            database_manager.db_export_all(container_dump_path)
            self.services_manager.compose.cp(
                f"global-db:{container_dump_path}",
                str(host_dump_path),
                stream=False,
            )

            compressed_dump_path = host_dump_path.with_suffix(".sql.gz")
            with host_dump_path.open("rb") as plain, gzip.open(compressed_dump_path, "wb") as compressed:
                shutil.copyfileobj(plain, compressed)
            host_dump_path.unlink()

        record_dump_backup(
            self.backup_manager.restore_manifest,
            compressed_dump_path,
            engine_image,
            sample_site=self._sample_site_for_restore_doc(),
        )
        return compressed_dump_path

    def _sample_site_for_restore_doc(self) -> tuple[str, str] | None:
        """One real site + its db login user, best-effort, for RESTORE.txt's dump entry.

        `SHOW DATABASES` and a root connect both pass on a restored server whose site grants
        never got flushed back into memory -- a root-scoped verify cannot tell that state apart
        from a genuinely working one (see `_restore_dump_into_server`'s docstring). Naming one
        real site lets the restore text include the one check that can: a login as that site.
        """
        for _bench_name, compose_path in self.benches_manager.get_all_benches().items():
            bench_path = compose_path.parent
            sites_dir = host_bench_dir(bench_path) / "sites"
            if not sites_dir.is_dir():
                continue
            for site in sorted(read_sites_on_disk(bench_path)):
                site_config_path = sites_dir / site / "site_config.json"
                if not site_config_path.is_file():
                    continue
                try:
                    site_config = json.loads(site_config_path.read_text())
                    db_user = site_config.get("db_user") or site_config["db_name"]
                except (OSError, ValueError, KeyError):
                    continue
                return site, db_user
        return None

    def _undo_admin_tools_and_config_services(self):
        """Put the compose file and the global fm config back, then run the engine datadir
        rollback ladder if this run's engine step touched the live datadir.
        """
        compose_path = self.services_manager.compose_file_manager.compose_path

        for backup in self.backup_manager.backups:
            if backup.src == compose_path:
                self._restore_and_track(backup, "the services compose file")
                break

        for backup in self.backup_manager.backups:
            if backup.src == CLI_FM_CONFIG_PATH:
                self._restore_and_track(backup, "the global fmx config")
                break

        self._rollback_engine_datadir()

    def _rollback_engine_datadir(self):
        """Dispatches to whichever ladder this run's engine step actually touched -- bind-mount
        or named volume -- or does nothing if it touched neither (no upgrade ran, or it never
        got far enough to stop the live engine, or it stopped the engine but a refusal ahead of
        the new image's own start left the datadir/volume untouched).
        """
        state = getattr(self, "_engine_rollback_state", None)
        if state is None or (state.datadir is None and state.volume is None):
            return
        if not state.new_image_started:
            # Stopped for the pre-upgrade copy/dump, then refused (disk gate, archive-tier
            # floor, ...), or interrupted (Ctrl-C) before the new image ever ran against this
            # data: parking it now would discard the one intact copy to "recover" from a risk
            # that never happened.
            location = state.datadir if state.datadir is not None else state.volume
            compose_file_manager = self.services_manager.compose_file_manager
            # The stop that got this far may itself have been interrupted mid-flight -- the
            # SIGTERM it sent can still be draining when this runs. A later, UNTARGETED
            # `compose up` (`_start_restored_global_stack`) sees whatever state docker reports
            # at THAT instant and does nothing if the container still looks "running"; the
            # pending SIGTERM then finishes it off moments later, with nothing left to retry
            # it. Confirming the stop and force-recreating HERE, instead of trusting that
            # later call, is what closes that race -- measured leaving a host with every bench
            # dark until an unrelated later command happened to start the services back up.
            with contextlib.suppress(DockerException):
                self.services_manager.compose.stop(
                    services=["global-db"], timeout=120, exec_timeout=ENGINE_STOP_EXEC_TIMEOUT_SECONDS
                )
            self._confirm_global_db_stopped(compose_file_manager)
            try:
                with spinner(self.output, f"Starting {state.old_image} back up; its datadir was never touched"):  # type: ignore[arg-type]
                    self.services_manager.compose.up(
                        services=["global-db"],
                        force_recreate=True,
                        detach=True,
                        pull="missing",
                        exec_timeout=COMPOSE_RECREATE_EXEC_TIMEOUT_SECONDS,
                    )
                MariaDBManager(
                    DatabaseServerServiceInfo.import_from_compose_file("global-db", compose_file_manager),
                    compose_file_manager,
                    self.services_manager.docker,
                    output_handler=self.output,
                ).wait_till_db_start()
            except (DockerException, DatabaseServiceStartTimeout) as e:
                self.rollback_incomplete.append(
                    "the global database engine (stopped for the upgrade, did not come back up)"
                )
                self.output.warning(
                    f"The global database engine was stopped for the upgrade but never started "
                    f"on the new image; {location} is untouched, but it did not come back up on "
                    f"{state.old_image} ({e}). Start it with: fmx services start"
                )
            else:
                self.rollback_reverted.append("the global database engine")
                self.output.effect(
                    f"The global database engine was stopped for the upgrade but never started "
                    f"on the new image; {location} is untouched, and {state.old_image} is back up."
                )
            self._engine_rollback_state = None
            return
        if state.datadir is not None:
            self._rollback_datadir_bind_mount(state)
        else:
            self._rollback_engine_volume(state)

    def _repoint_compose_at_new_engine_image(self) -> None:
        """Called only when the datadir/volume rollback has nothing to restore FROM
        (`--skip-db-backup`): the data is staying on the new engine no matter what, so the
        compose a prior restore just put back must be re-pointed there too, reusing the exact
        rewrite `_upgrade_global_db_engine` applied forward -- this IS the "compose image needs
        to be advanced to match" resolution that guard's own refusal message names, applied here
        instead of left for an operator to hit on the next `fmx migrate`. A missing service
        (restored compose carries no global-db at all) leaves the compose as the generic
        restore put it; `_rollback_engine_datadir`'s callers already warn when the datadir/volume
        itself cannot be found either, and this failure mode is no worse than that one.
        """
        compose_file_manager = self.services_manager.compose_file_manager
        compose_file_manager.reload()
        engine = (compose_file_manager.yml.get("services") or {}).get("global-db")
        if engine is None:
            return
        rewrite_global_db_service(engine, image=upstream_images()["mariadb"])
        compose_file_manager.write_to_file()

    def _confirm_global_db_stopped(self, compose_file_manager) -> None:
        """`compose.stop` is often wrapped in `contextlib.suppress(DockerException)` by its
        caller: a stop that times out or errors must not abort a rollback rung, since every rung
        here exists to recover when something upstream already failed. But suppressing the STOP
        CALL's own exception is not the same as the CONTAINER actually being down, and parking a
        datadir, copying a volume, or taking the pre-upgrade copy while it is still live hot-copies
        data a running engine can still be writing to. Shared by the forward engine-upgrade stop
        (ahead of the pre-upgrade copy and the image rewrite), `_backup_global_db_before_upgrade`'s
        own defensive check, and every rollback rung's stop before touching data -- this asks
        docker directly, after the attempt, instead of trusting `stop`'s exit code.
        """
        container = compose_file_manager.get_container_names().get("global-db")
        if container is None:
            return
        try:
            statuses = self.services_manager.compose.get_all_services_status()
        except DockerException:
            # Cannot even ask the daemon: no worse off than an exit-code check already
            # accepted -- "stop's outcome is unknown" -- so this falls through rather than
            # raising over a daemon that will not answer either question.
            return
        for status in statuses:
            if status.get("Name") == container and status.get("State") == "running":
                raise FrappeManagerException(
                    "Refusing to continue: global-db is still running after `docker compose "
                    "stop`. Its datadir/volume cannot be parked, copied or backed up while it "
                    "is live. Stop it by hand (`docker stop`/`docker kill` the container) and "
                    "re-run."
                )

    def _compress_rollback_park(self, src: Path, *, label: str) -> Path:
        """Shrinks a just-parked datadir in place, on the spot: on the archive tier a park is
        itself a second full-size copy of data that tier was chosen because there is no room
        for, so this runs the moment the park lands, before the very next rung (the restore)
        can need the room back. Same non-negotiable as `_compress_datadir_backup`'s own
        success-path compression: a failure here is a warning, never raised, and leaves the
        uncompressed directory exactly in place -- worse disk usage, never a worse outcome.
        Returns whichever path is now the real one, compressed or not, so callers never have
        to track which branch ran.
        """
        if not src.exists():
            return src
        archive = src.with_name(f"{src.name}.tar.gz")
        try:
            with tarfile.open(archive, "w:gz") as tar:
                tar.add(src, arcname=src.name)
            if not archive.exists() or archive.stat().st_size == 0:
                raise FrappeManagerException("the archive is missing or empty")
        except Exception as e:
            self.output.warning(
                f"Could not compress {label} at {src} ({e}); it stays uncompressed, spending "
                "more disk than planned but nothing is lost."
            )
            archive.unlink(missing_ok=True)
            return src
        shutil.rmtree(src)
        self.output.effect(
            f"Compressed {label} to {archive} ({format_size(archive.stat().st_size)}) and removed {src}"
        )
        return archive

    def _rollback_datadir_bind_mount(self, state: _EngineUpgradeRollbackState) -> None:
        """Unconditional, destroys nothing: move the upgraded directory aside, put the
        pre-upgrade copy/archive back, start the old engine and verify it against the
        pre-upgrade record (database list, tables, row counts). On a mismatch -- OR on a
        failure to even start the restored engine -- move the restored directory aside too
        and load the pre-upgrade dump into a fresh one. Only once THAT also fails (loading
        the dump, or starting the fresh engine to load it into) does this stop, exit 1, and
        name every path still worth recovering from by hand.

        "Destroys nothing" means something different on the ARCHIVE tier, and has to: that
        tier is chosen precisely because the host has no room for a second full-size copy of
        the datadir (`_choose_disk_tier`'s own bar), and an uncompressed park IS one -- keeping
        two of them, as this used to, spent exactly the room the dump rung below needs
        (measured, case M8: a 665 MB-free archive-tier host ended needing 770 MB for the dump
        reload with 60 MB free, three artifacts kept and the database still down). So here:
        the upgraded datadir is parked then compressed IN PLACE, immediately -- it is not a
        copy of anything else already kept, so it stays, just smaller. The restored-but-
        unverified copy is not parked at all: it was extracted moments ago from the
        pre-upgrade archive sitting right next to it, so parking it would be a second
        full-size copy of data the archive already holds, kept for free. Both terminal
        messages below still name where that data lives either way.
        """

        if state.datadir_backup is None and state.dump_path is None:
            # The restore loops above (down()'s generic one and this run's own compose/config
            # restore) already put the OLD-image compose back on disk, unconditionally, before
            # this ladder ever learns whether there is anything to roll the datadir back FROM.
            # Left alone, that pairs the old engine with a datadir already moved to the new
            # redo log format -- exactly the mismatch `_upgrade_global_db_engine`'s own
            # version-stamp guard refuses to start on next run ("Unsupported redo log format").
            # Re-pointing the compose at the new image now keeps the WORKING pair the forward
            # run actually produced (new image, new data) instead of splitting it back apart.
            self._repoint_compose_at_new_engine_image()
            self.output.warning(
                "The global database datadir was upgraded in place and there is no pre-upgrade "
                "backup (--skip-db-backup was in effect). It is NOT rolled back: the datadir stays "
                "on the new engine, and the compose was left pointing at that image to match."
            )
            self.rollback_incomplete.append("the global database (no pre-upgrade backup kept)")
            return

        # Set together or not at all (`_upgrade_global_db_engine`'s own skip_dump gate), so a
        # tier is known whenever there is anything below to restore from.
        tier = state.datadir_backup["tier"] if state.datadir_backup is not None else None

        compose_file_manager = self.services_manager.compose_file_manager
        # The generic restore loop in down() already put the ORIGINAL compose back on disk,
        # ahead of this call; reload picks that up instead of the in-memory, already-upgraded
        # document this migration instance built.
        compose_file_manager.reload()
        engine = (compose_file_manager.yml.get("services") or {}).get("global-db")
        if engine is None:
            self.output.warning(
                f"Could not find global-db in the restored compose file; the datadir is left "
                f"as upgraded at {state.datadir}."
            )
            self.rollback_incomplete.append("the global database engine (datadir left upgraded)")
            return

        session_dir = self.backup_manager.backup_dir
        services_dir = compose_file_manager.compose_path.parent
        parked_upgraded_dir = session_dir / "mariadb-datadir-upgraded"
        parked_mismatch_dir: Path | None = None
        # Set only when the archive tier skips the mismatch park below: names what that park
        # would have held and where the same data still lives, so both failure messages read
        # the same whether a park happened or not.
        mismatch_evidence_note = ""

        write_marker(services_dir, engine="mariadb", parked_to=parked_upgraded_dir)
        try:
            with (
                spinner(self.output, "Stopping the upgraded engine to roll back its datadir"),  # type: ignore[arg-type]
                contextlib.suppress(DockerException),
            ):
                self.services_manager.compose.stop(
                    services=["global-db"], timeout=120, exec_timeout=ENGINE_STOP_EXEC_TIMEOUT_SECONDS
                )
            self._confirm_global_db_stopped(compose_file_manager)

            self.backup_manager.park_directory(state.datadir, parked_upgraded_dir, allow_restore=False)
            if tier == "archive":
                parked_upgraded_dir = self._compress_rollback_park(parked_upgraded_dir, label="the upgraded datadir")

            if state.datadir_backup is not None:
                self._restore_datadir_backup(state.datadir_backup, state.datadir)

                try:
                    with spinner(self.output, f"Starting the previous engine ({state.old_image}) on the restored datadir"):  # type: ignore[arg-type]
                        self.services_manager.compose.up(
                            services=["global-db"],
                            force_recreate=True,
                            detach=True,
                            pull="missing",
                            exec_timeout=COMPOSE_RECREATE_EXEC_TIMEOUT_SECONDS,
                        )
                    restored_manager = MariaDBManager(
                        DatabaseServerServiceInfo.import_from_compose_file("global-db", compose_file_manager),
                        compose_file_manager,
                        self.services_manager.docker,
                        output_handler=self.output,
                    )
                    restored_manager.wait_till_db_start()
                    # Inside the SAME try as the start: a verification query can fail exactly the
                    # way starting the engine can (a crash-looping container that answers
                    # `compose.up` but never accepts a connection), so a `DockerException` here
                    # must fold into the same "could not trust this restore" outcome a start
                    # failure or a mismatch already produce, not escape as unhandled.
                    #
                    # This is a database/table-list and ESTIMATED row-count comparison
                    # (`_engine_state_snapshot`'s own docstring), never an exact data check --
                    # calling a match "verified" would claim more than it checked.
                    matches_pre_upgrade_record = state.pre_upgrade_record is not None and (
                        self._engine_state_snapshot(restored_manager) == state.pre_upgrade_record
                    )
                except (DockerException, DatabaseServiceStartTimeout):
                    matches_pre_upgrade_record = False
                if matches_pre_upgrade_record:
                    clear_marker(services_dir)
                    self.output.effect(
                        f"Rolled back the global database engine to {state.old_image}; its database/table "
                        "list and estimated row counts match the pre-upgrade record."
                    )
                    self.rollback_reverted.append("the global database engine")
                    return

                with contextlib.suppress(DockerException):
                    self.services_manager.compose.stop(
                        services=["global-db"], timeout=120, exec_timeout=ENGINE_STOP_EXEC_TIMEOUT_SECONDS
                    )
                self._confirm_global_db_stopped(compose_file_manager)
                if tier == "archive":
                    # Identical to the pre-upgrade archive at state.datadir_backup["path"],
                    # extracted from nothing else moments ago: parking a second full-size copy
                    # here would spend exactly the room the dump rung below needs, for data
                    # the archive already holds.
                    shutil.rmtree(state.datadir, ignore_errors=True)
                    mismatch_evidence_note = (
                        "the restored-but-unverified copy was not kept separately on this "
                        f"host's archive tier -- it is exactly the pre-upgrade archive at "
                        f"{state.datadir_backup['path']}, re-extract that if you need it"
                    )
                else:
                    parked_mismatch_dir = session_dir / "mariadb-datadir-restored-mismatch"
                    self.backup_manager.park_directory(state.datadir, parked_mismatch_dir, allow_restore=False)

            if state.dump_path is None:
                self.rollback_incomplete.append("the global database engine (ladder exhausted, see below)")
                # Built, not printed: the rest of the unwind (the stack restart, the
                # per-migration report, any older migration still on the undo stack, the
                # ledger rewind) still has to run and must not scroll past this message --
                # `TerminalRollbackFailure` carries it to `_rollback_all`, the one place that
                # displays it, as the true last line.
                raise TerminalRollbackFailure(
                    "The restored datadir copy did not verify, and there is no pre-upgrade dump to "
                    f"fall back to. Nothing destroyed: the upgraded datadir is at {parked_upgraded_dir}"
                    + (
                        f", the restored-but-unverified one at {parked_mismatch_dir}"
                        if parked_mismatch_dir
                        else f"; {mismatch_evidence_note}"
                        if mismatch_evidence_note
                        else ""
                    )
                    + ". Restore one of them by hand."
                )

            state.datadir.mkdir(parents=True, exist_ok=True)
            try:
                with spinner(self.output, f"Starting a fresh {state.old_image} to load the pre-upgrade dump"):  # type: ignore[arg-type]
                    self.services_manager.compose.up(
                        services=["global-db"],
                        force_recreate=True,
                        detach=True,
                        pull="missing",
                        exec_timeout=COMPOSE_RECREATE_EXEC_TIMEOUT_SECONDS,
                    )
                fresh_manager = MariaDBManager(
                    DatabaseServerServiceInfo.import_from_compose_file("global-db", compose_file_manager),
                    compose_file_manager,
                    self.services_manager.docker,
                    output_handler=self.output,
                )
                fresh_manager.wait_till_db_start()
                # A failure to START the fresh engine is folded into the SAME "also failed"
                # report as a failure to load the dump into it: both leave the recovery paths
                # below as the only way forward, so both are reported there.
                self._restore_dump_into_server(
                    fresh_manager,
                    state.dump_path,
                    datadir=state.datadir,
                    pre_upgrade_datadir_bytes=(
                        state.datadir_backup["total_bytes"] if state.datadir_backup else None
                    ),
                )
            except Exception as e:
                self.rollback_incomplete.append("the global database engine (ladder exhausted, see below)")
                raise TerminalRollbackFailure(
                    "Loading the pre-upgrade dump into a fresh datadir ALSO failed "
                    f"({e}). Nothing destroyed. Recover from by hand: the upgraded datadir at "
                    f"{parked_upgraded_dir}, "
                    + (
                        f"the restored-but-unverified one at {parked_mismatch_dir}, "
                        if parked_mismatch_dir
                        else f"{mismatch_evidence_note}, "
                        if mismatch_evidence_note
                        else ""
                    )
                    + f"and the pre-upgrade dump at {state.dump_path}."
                ) from e

            clear_marker(services_dir)
            self.output.effect(
                f"Rolled back the global database engine to {state.old_image} by loading the "
                "pre-upgrade dump into a fresh datadir."
            )
            self.rollback_reverted.append("the global database engine")
        finally:
            self._engine_rollback_state = None

    def _archive_rollback_park_volume(self, volume: str, dest: Path, *, label: str) -> None:
        """Streams the live volume straight to a host-side compressed archive, never through
        an intermediate full-size volume copy: the volume disk is the scarce resource the
        archive tier was chosen over (`_choose_volume_disk_tier` picks it precisely because
        docker's own storage has no room for one more full copy), and `_volume_copy` would
        make one. Same tar invocation `_compress_volume_backup` already uses for the
        success-path backup, reused here for a park instead.
        """
        dest.parent.mkdir(parents=True, exist_ok=True)
        output = run_command_with_exit_code(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{volume}:/data:ro",
                "-v",
                f"{dest.parent}:/backup",
                "alpine:3",
                "tar",
                "-czf",
                f"/backup/{dest.name}",
                "-C",
                "/data",
                ".",
            ],
            stream=False,
        )
        if output.exit_code != 0 or not dest.exists() or dest.stat().st_size == 0:
            raise FrappeManagerException(f"Could not archive {label} ({volume}): tar exited {output.exit_code}")
        self.output.effect(f"Archived {label} to {dest} ({format_size(dest.stat().st_size)})")

    @staticmethod
    def _volume_hand_restore_hint(source: "Path | str", volume: str) -> str:
        """One `docker run` line an operator can paste, shaped by what `source` actually is --
        a parked volume name (copy tier) or a host-side archive path (archive tier, where a
        park was compressed straight to disk and never existed as a second volume at all)."""
        if isinstance(source, Path):
            return (
                f"docker run --rm -v {source.parent}:/backup:ro -v {volume}:/to alpine "
                f"sh -c 'tar -xzf /backup/{source.name} -C /to'"
            )
        return f"docker run --rm -v {source}:/from:ro -v {volume}:/to alpine sh -c 'cp -a /from/. /to/'"

    def _rollback_engine_volume(self, state: _EngineUpgradeRollbackState) -> None:
        """Named-volume counterpart of `_rollback_datadir_bind_mount`: same rungs (restore,
        start, verify, fall back to the dump, never destroy), but nothing is MOVED -- a docker
        volume cannot be renamed -- so every rung that would park a directory instead copies the
        live volume's data into a NEW volume first and only then clears the live one, which
        stays attached to the compose service under its original name throughout.

        Same archive-tier economics as the bind-mount ladder, for the same reason: that tier
        is chosen because docker's OWN volume storage has no room for one more full-size
        copy, and `_volume_copy` would make one -- twice, the way this used to. The upgraded
        volume is streamed straight to a host-side compressed archive instead
        (`_archive_rollback_park_volume`), never through an intermediate full volume at all.
        The restored-but-unverified copy is not parked as a volume either: it is exactly the
        pre-upgrade archive still sitting on the host, re-extracted moments ago, so a second
        full-size volume here would spend the room the dump rung below needs for data
        already kept.
        """
        if state.volume_backup is None and state.dump_path is None:
            # Same trap as `_rollback_datadir_bind_mount`'s twin branch: the restore loops
            # above already put the OLD-image compose back on disk before this ladder learns
            # there is nothing to restore the volume FROM. Re-point it at the new image so
            # compose and volume stay the working pair the forward run produced.
            self._repoint_compose_at_new_engine_image()
            self.output.warning(
                "The global database volume was upgraded in place and there is no pre-upgrade "
                "backup (--skip-db-backup was in effect). It is NOT rolled back: the volume stays "
                "on the new engine, and the compose was left pointing at that image to match."
            )
            self.rollback_incomplete.append("the global database (no pre-upgrade backup kept)")
            return

        tier = state.volume_backup["tier"] if state.volume_backup is not None else None

        compose_file_manager = self.services_manager.compose_file_manager
        compose_file_manager.reload()
        engine = (compose_file_manager.yml.get("services") or {}).get("global-db")
        if engine is None:
            self.output.warning(
                f"Could not find global-db in the restored compose file; the volume {state.volume} "
                "is left as upgraded."
            )
            self.rollback_incomplete.append("the global database engine (volume left upgraded)")
            return

        session_dir = self.backup_manager.backup_dir
        services_dir = compose_file_manager.compose_path.parent
        timestamp = self.backup_manager.migration_timestamp
        parked_upgraded_volume = f"{state.volume}-upgraded-{timestamp}"
        parked_upgraded_archive: Path | None = None
        parked_mismatch_volume: str | None = None
        # Set only when the archive tier skips the mismatch park below: names what that park
        # would have held and where the same data still lives.
        mismatch_evidence_note = ""

        write_marker(services_dir, engine="mariadb", parked_to=Path(parked_upgraded_volume))
        try:
            with (
                spinner(self.output, "Stopping the upgraded engine to roll back its volume"),  # type: ignore[arg-type]
                contextlib.suppress(DockerException),
            ):
                self.services_manager.compose.stop(
                    services=["global-db"], timeout=120, exec_timeout=ENGINE_STOP_EXEC_TIMEOUT_SECONDS
                )
            self._confirm_global_db_stopped(compose_file_manager)

            # Preserve the upgraded data before touching the live volume -- a full copy-then-
            # clear on the copy tier (no rename for a docker volume), a direct host-side
            # archive stream on the archive tier (never a second full volume at all).
            if tier == "archive":
                parked_upgraded_archive = session_dir / "mariadb-volume-upgraded.tar.gz"
                self._archive_rollback_park_volume(state.volume, parked_upgraded_archive, label="the upgraded volume")
            else:
                self._volume_copy(state.volume, parked_upgraded_volume)
            self._volume_clear(state.volume)

            if state.volume_backup is not None:
                self._restore_volume_backup(state.volume_backup, state.volume)

                try:
                    with spinner(self.output, f"Starting the previous engine ({state.old_image}) on the restored volume"):  # type: ignore[arg-type]
                        self.services_manager.compose.up(
                            services=["global-db"],
                            force_recreate=True,
                            detach=True,
                            pull="missing",
                            exec_timeout=COMPOSE_RECREATE_EXEC_TIMEOUT_SECONDS,
                        )
                    restored_manager = MariaDBManager(
                        DatabaseServerServiceInfo.import_from_compose_file("global-db", compose_file_manager),
                        compose_file_manager,
                        self.services_manager.docker,
                        output_handler=self.output,
                    )
                    restored_manager.wait_till_db_start()
                    # Inside the SAME try as the start -- see `_rollback_datadir_bind_mount`'s
                    # twin comment: a verification query can fail exactly the way starting the
                    # engine can, and must fold into the same outcome, not escape unhandled.
                    #
                    # Database/table-list and ESTIMATED row-count comparison, never an exact
                    # data check -- see `_engine_state_snapshot`'s docstring.
                    matches_pre_upgrade_record = state.pre_upgrade_record is not None and (
                        self._engine_state_snapshot(restored_manager) == state.pre_upgrade_record
                    )
                except (DockerException, DatabaseServiceStartTimeout):
                    matches_pre_upgrade_record = False
                if matches_pre_upgrade_record:
                    clear_marker(services_dir)
                    self.output.effect(
                        f"Rolled back the global database engine to {state.old_image}; its database/table "
                        "list and estimated row counts match the pre-upgrade record."
                    )
                    self.rollback_reverted.append("the global database engine")
                    return

                with contextlib.suppress(DockerException):
                    self.services_manager.compose.stop(
                        services=["global-db"], timeout=120, exec_timeout=ENGINE_STOP_EXEC_TIMEOUT_SECONDS
                    )
                self._confirm_global_db_stopped(compose_file_manager)
                if tier == "archive":
                    # Identical to the pre-upgrade archive at state.volume_backup["path"],
                    # extracted from nothing else moments ago: a second full-size volume here
                    # would spend exactly the room the dump rung below needs, for data the
                    # archive already holds.
                    self._volume_clear(state.volume)
                    mismatch_evidence_note = (
                        "the restored-but-unverified copy was not kept separately on this "
                        f"host's archive tier -- it is exactly the pre-upgrade archive at "
                        f"{state.volume_backup['path']}, re-extract that if you need it"
                    )
                else:
                    parked_mismatch_volume = f"{state.volume}-restored-mismatch-{timestamp}"
                    self._volume_copy(state.volume, parked_mismatch_volume)
                    self._volume_clear(state.volume)

            upgraded_source = parked_upgraded_archive if parked_upgraded_archive is not None else parked_upgraded_volume

            if state.dump_path is None:
                self.rollback_incomplete.append("the global database engine (ladder exhausted, see below)")
                raise TerminalRollbackFailure(
                    "The restored volume did not verify, and there is no pre-upgrade dump to fall "
                    f"back to. Nothing destroyed: the upgraded one is at {upgraded_source}"
                    + (
                        f", the restored-but-unverified one is {parked_mismatch_volume}"
                        if parked_mismatch_volume
                        else f"; {mismatch_evidence_note}"
                        if mismatch_evidence_note
                        else ""
                    )
                    + f". Restore it by hand: {self._volume_hand_restore_hint(upgraded_source, state.volume)}."
                )

            try:
                with spinner(self.output, f"Starting a fresh {state.old_image} to load the pre-upgrade dump"):  # type: ignore[arg-type]
                    self.services_manager.compose.up(
                        services=["global-db"],
                        force_recreate=True,
                        detach=True,
                        pull="missing",
                        exec_timeout=COMPOSE_RECREATE_EXEC_TIMEOUT_SECONDS,
                    )
                fresh_manager = MariaDBManager(
                    DatabaseServerServiceInfo.import_from_compose_file("global-db", compose_file_manager),
                    compose_file_manager,
                    self.services_manager.docker,
                    output_handler=self.output,
                )
                fresh_manager.wait_till_db_start()
                self._restore_dump_into_server(
                    fresh_manager,
                    state.dump_path,
                    volume=state.volume,
                    pre_upgrade_datadir_bytes=(
                        state.volume_backup["total_bytes"] if state.volume_backup else None
                    ),
                )
            except Exception as e:
                self.rollback_incomplete.append("the global database engine (ladder exhausted, see below)")
                raise TerminalRollbackFailure(
                    "Loading the pre-upgrade dump into a fresh volume ALSO failed "
                    f"({e}). Nothing destroyed. Recover from by hand: the upgraded one at "
                    f"{upgraded_source}, "
                    + (
                        f"the restored-but-unverified one {parked_mismatch_volume}, "
                        if parked_mismatch_volume
                        else f"{mismatch_evidence_note}, "
                        if mismatch_evidence_note
                        else ""
                    )
                    + f"and the pre-upgrade dump at {state.dump_path}."
                ) from e

            clear_marker(services_dir)
            self.output.effect(
                f"Rolled back the global database engine to {state.old_image} by loading the "
                "pre-upgrade dump into a fresh volume."
            )
            self.rollback_reverted.append("the global database engine")
        finally:
            self._engine_rollback_state = None

    @staticmethod
    def _restore_datadir_backup(backup: dict, canonical_path: Path) -> None:
        """Puts the pre-upgrade copy/archive back with a COPY, never a move: the session's own
        backup must survive in case this exact restore turns out wrong and the ladder falls
        back further.

        The archive's own member names are `datadir.name/...` (`_copy_datadir_with_disk_gate`
        tars `-C datadir.parent datadir.name`, exactly so a restore in a DIFFERENT run finds
        the same top-level entry), and `canonical_path` here is always that same original
        datadir path, so extracting into its PARENT reproduces `canonical_path` itself as the
        archive's own top-level member -- extracting into `canonical_path` directly nests a
        second `datadir.name` segment underneath it instead, leaving the engine started
        against an effectively empty datadir (caught live: every verification on the archive
        tier mismatched for exactly this reason, burning the rung for nothing).
        """
        if backup["tier"] == "copy":
            shutil.copytree(backup["path"], canonical_path)
        else:
            canonical_path.parent.mkdir(parents=True, exist_ok=True)
            with tarfile.open(backup["path"], "r:gz") as tar:
                tar.extractall(canonical_path.parent, filter="data")

    @staticmethod
    def _live_datadir_free_bytes(database_manager: MariaDBManager) -> int:
        """`df` run inside the ALREADY-RUNNING engine container against its own datadir mount --
        not a throwaway probe container like `_volume_free_bytes`, because what matters here is
        the live engine's own view of the volume it is loading into right now, the same VM-disk
        trap `_volume_total_bytes`/`_volume_free_bytes` dodge for a named volume on macOS.
        """
        output = database_manager.docker_client.compose.exec(
            database_manager.run_on_compose_service,
            command="df -Pk /var/lib/mysql",
            stream=False,
            expected_failure=True,
            exec_timeout=LIVE_ENGINE_FREE_BYTES_PROBE_EXEC_TIMEOUT_SECONDS,
        )
        # "\n", never "": see `_volume_free_bytes`'s identical comment -- joining stdout's LIST
        # of lines without a separator welds df's header onto its data row.
        available_kb = int("\n".join(output.stdout).strip().splitlines()[-1].split()[3])  # type: ignore[union-attr]
        return available_kb * 1024

    def _run_query_with_disk_watch(
        self,
        database_manager: MariaDBManager,
        query: str,
        *,
        watch_free_bytes,
        container_name: str | None,
    ) -> None:
        """Runs a long SQL load on a background thread while polling the filesystem the engine
        actually writes to. A floor breach `docker kill`s the CONTAINER, never the local client
        subprocess: InnoDB retries a redo/undo write under ENOSPC forever rather than erroring,
        so the client sits in poll_schedule_timeout right alongside the server -- killing only
        the client leaves the wedged server untouched, exactly the captured 36-minute hang this
        exists to cut short. There is no gentler option here: this IS the last rung.
        """
        outcome: dict[str, BaseException | None] = {}

        def _run() -> None:
            try:
                database_manager.db_run_query(query, exec_timeout=None)
            except BaseException as e:  # noqa: BLE001 -- relayed to the polling thread, never swallowed
                outcome["error"] = e
            else:
                outcome["error"] = None

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        breached = False
        while worker.is_alive():
            if watch_free_bytes() < DISK_SAFETY_FLOOR_BYTES:
                breached = True
                if container_name:
                    run_command_with_exit_code(["docker", "kill", container_name], stream=False, expected_failure=True)
                break
            time.sleep(2)
        worker.join()

        if breached:
            raise FrappeManagerException(
                "Aborted the dump reload: free space dropped below the "
                f"{format_size(DISK_SAFETY_FLOOR_BYTES)} safety floor while loading, and the engine "
                "container was killed to stop it wedging the way the pre-fix hang did. The fresh "
                "datadir this rung was loading into is now PARTIALLY LOADED and inconsistent, NOT "
                "the empty one it started from -- do not start the engine against it as-is. Free "
                "space, then either retry this rung on a new empty datadir or recover one of the "
                "paths named below by hand."
            )
        error = outcome.get("error")
        if error is not None:
            raise error

    def _restore_dump_into_server(
        self,
        database_manager: MariaDBManager,
        dump_path: Path,
        *,
        datadir: Path | None = None,
        volume: str | None = None,
        pre_upgrade_datadir_bytes: int | None = None,
    ) -> None:
        """Loads the whole-engine dump into a server already running against a fresh, empty
        datadir -- the deepest rung of the ladder, reached only once the physical restore's own
        verification has failed. Below this there is nothing but telling the operator to recover
        by hand, which is why this refuses to even START a load that cannot fit, and watches the
        disk instead of a wall clock while it runs: the measured failure here was an engine
        wedged by ENOSPC for 36 minutes, not a slow-but-honest load, so `exec_timeout=None` below
        stays unbounded on purpose -- a timeout would both miss this failure and falsely kill a
        legitimately long restore against a big engine.

        Unlike the datadir/volume rungs above it, this one never restarts the engine after
        loading: MariaDB reads grant tables into memory only at startup or on an explicit FLUSH
        PRIVILEGES, so a `source` into this already-running fresh server restores every user row
        to disk while the server keeps answering with the empty-datadir privilege set it booted
        with -- every site's connect then fails Access denied against an engine that is otherwise
        healthy (measured: case M10, 500 for 240s, never recovering). The flush below is needed
        even though `db_export_all` also bakes `--flush-privileges` into the dump FILE: a dump
        taken by an older fmx, already sitting on an operator's host, has none of that, and this
        rung has to restore those too.
        """
        # The filesystem that actually fills is the one under the ENGINE's datadir, not the host
        # path the dump happened to land on: a bind mount is a real host path `shutil.disk_usage`
        # reads directly; a named volume lives inside the Docker Desktop VM on macOS, unreachable
        # from this host process, so free space has to come from `_live_datadir_free_bytes`
        # instead. Watching the dump's OWN directory here would be worse than no watch at all --
        # protected-looking but blind to the mount that actually wedged.
        watch_free_bytes = (
            (lambda: shutil.disk_usage(datadir).free)  # noqa: E731
            if datadir is not None
            else (lambda: self._live_datadir_free_bytes(database_manager))  # noqa: E731
        )

        required_bytes = DISK_SAFETY_FLOOR_BYTES + (
            pre_upgrade_datadir_bytes
            if pre_upgrade_datadir_bytes is not None
            else dump_path.stat().st_size * DUMP_RELOAD_SIZE_FALLBACK_MULTIPLIER
        )
        free_bytes = watch_free_bytes()
        if free_bytes < required_bytes:
            raise FrappeManagerException(
                f"Refusing to load the pre-upgrade dump: it needs about {format_size(required_bytes)} "
                f"free to have a chance of fitting, and only {format_size(free_bytes)} is free. "
                "Loading it anyway would run the engine out of disk mid-load and wedge it instead "
                "of failing. Free up space before retrying this rung."
            )

        container_name = self.services_manager.compose_file_manager.get_container_names().get("global-db")
        plain_name = dump_path.name.removesuffix(".gz")
        container_dump_path = CONTAINER_TMP / plain_name
        host_plain_path = dump_path.parent / plain_name
        with gzip.open(dump_path, "rb") as compressed, host_plain_path.open("wb") as plain:
            shutil.copyfileobj(compressed, plain)
        try:
            self.services_manager.compose.cp(str(host_plain_path), f"global-db:{container_dump_path}", stream=False)
            # `db_run_query` supplies the `-e` itself: passing another one made mysql read the
            # SECOND `-e` as the statement and the quoted path as a database name, so every
            # dump load died with "Unknown database 'source /tmp/...sql'". The deepest rung of
            # the ladder, so nothing reached it until a live drill did.
            self._run_query_with_disk_watch(
                database_manager,
                shlex.quote(f"source {container_dump_path}"),
                watch_free_bytes=watch_free_bytes,
                container_name=container_name,
            )
            # See the docstring's trap: this server never restarts after the source above, so
            # nothing else makes it reread the grant tables the dump just restored to disk.
            database_manager.db_run_query("'FLUSH PRIVILEGES;'")
        finally:
            host_plain_path.unlink(missing_ok=True)

    @step(
        area="benches",
        order=32,
        does="retag and rewrite this bench's compose onto the renamed services, recreating its containers",
        changes="this bench's compose and running containers",
        stops_benches=True,
    )
    def _service_rename_bench(self, bench: MigrationBench):
        # Idempotent re-application: normally `migrate_services` already rewrote this
        # bench; this run covers a bench restored from backup or migrated later through
        # the bench gate, and stamps its version through the executor as usual.
        was_running = bench.running
        changed = self._rewrite_bench_files(bench)
        # `fmx start` can SEE a bench whose containers no longer match this just-rewritten
        # compose, but it only reports the mismatch -- recreating is this migration's call to
        # make, not a later command's. Left alone, every container keeps running the
        # PRE-rewrite image and config until an operator happens to run `fmx restart
        # --recreate` by hand.
        if changed and was_running:
            bench.compose.down(
                remove_orphans=True, volumes=False, timeout=DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS, stream=False
            )
            # `migrate_bench` calls `_republish_site_map` for every running bench right after
            # this returns, which recreates frappe/nginx again and is the first point the proxy
            # can route here, so the external wait inside `_start_bench` would just burn its
            # full deadline.
            self._start_bench(bench, verify_externally=False)

    def _check_bench_tier_images_pullable(self) -> None:
        """Abort the migration, with every bench still up, if the bench-tier images this
        migration's retag is about to name are not pullable right now.

        Same tag `retag_fm_images` writes (`_get_image_tag_for_migration`, override-aware), so
        this check and the retag can never disagree about which reference is being promised.
        One manifest fetch per image -- no pull, nothing touched -- while every bench is still
        running.
        """
        tag = self._get_image_tag_for_migration()
        images = [f"{FM_IMAGE_PREFIX}-{component}:{tag}" for component in ("frappe", "nginx")]
        # The benches' OWN pins as well as fmx's two. A bench carries third-party images fmx's
        # templates do not name (measured on a 0.19.0 host: redis:6.2-alpine, adminer:4), and
        # checking only fmx's pair let the migration report success on four benches that then
        # could not start. Migrated-but-unstartable is a worse place to leave an operator than
        # either refusing here, while everything is still up, or fetching them.
        from frappe_manager.docker.compose_file import ComposeFile

        # `get_all_benches` returns {name: <bench>/docker-compose.yml}, the FILE and not the
        # directory. Joining "docker-compose.yml" onto it built a path that can never exist, so
        # every bench was skipped in silence and the check kept covering only fmx's own pair:
        # measured on a production clone, where a deliberately unreachable tag in a bench's
        # compose did not appear in the log once and the migration completed.
        for bench_name, compose_path in self.benches_manager.get_all_benches().items():
            if not compose_path.exists():
                self.logger.debug(f"[image preflight] {bench_name} has no compose at {compose_path}")
                continue
            try:
                for info in ComposeFile(loadfile=compose_path).get_all_images().values():
                    reference = info["image"] if isinstance(info, dict) else str(info)
                    if reference not in images:
                        images.append(reference)
            except (OSError, ValueError, KeyError, TypeError) as e:
                # A malformed or unreadable compose is not this check's to refuse: the steps that
                # own that file report it. Deliberately NOT `except Exception`, which swallowed a
                # NameError here and made the whole loop a silent no-op -- the same silence this
                # check exists to end.
                self.logger.debug(f"[image preflight] could not read {bench_name}'s compose: {e}")
        for image in images:
            try:
                run_command_with_exit_code(
                    ["docker", "manifest", "inspect", image], stream=False, expected_failure=True
                )
            except DockerException as e:
                error = (
                    "\n".join(e.output.stderr).strip()
                    or "\n".join(e.output.stdout).strip()
                    or f"docker exited {e.output.exit_code}"
                )
                self.output.display_error(
                    f"⛔ The fmx {self.version} images are not available ({image}: {error}). "
                    # Not "Nothing was changed": on a host that started below 0.20.0 the earlier
                    # migration in the chain has already applied and stamped the ledger, so that
                    # sentence contradicted the version an operator then reads when deciding
                    # whether a rollback is safe. This step's own claim is the true one.
                    f"No bench was touched by the {self.version} upgrade and every bench is still running",
                    emoji_code="",
                )
                from frappe_manager.metadata_manager import FMConfigManager
                from frappe_manager.output_manager import blocks

                # The ledger as it stands right now, not as it was when this command started: an
                # earlier migration in the chain may have applied and stamped it, and an operator
                # who typed one command is otherwise left to discover that version on the NEXT
                # run and wonder what moved it.
                applied = FMConfigManager.import_from_toml().get_system_migration_version()
                if applied is not None and str(applied) != str(self.version):
                    blocks.fact(
                        self.output,
                        "  Already applied",
                        f"{applied}, kept -- re-running continues from there",
                    )
                self.output.print(
                    "  Try again once they are published, or check your network/registry access",
                    emoji_code="",
                )
                raise MigrationExceptionInBench(
                    f"fmx {self.version} images are not available: {image}: {error}"
                ) from e

        # Fetched here, not left to the first `fmx start`: a migration is an explicit, consented
        # upgrade that already reaches the registry for the manifest check above, and leaving an
        # image absent produced four benches that migrated cleanly and then refused to start.
        # This is the opposite of `fmx start`'s rule on purpose -- a start must never quietly
        # reach a registry, which is why the pull lives in the step the operator asked for.
        missing = [image for image in images if not self.services_manager.docker.image_exists(image)]
        if missing:
            self.output.change_head(f"Fetching {len(missing)} image(s) this upgrade needs")
            for image in missing:
                try:
                    # Streamed, not captured: a multi-GB fetch on a slow link is minutes of
                    # nothing otherwise, and a migration that appears to stall is the one an
                    # operator interrupts. live_lines collapses docker's redraws to one line
                    # per layer state.
                    self.output.change_head(f"Pulling image {image}")
                    self.output.live_lines(
                        cast("Iterator[tuple[str, bytes]]", self.services_manager.docker.pull(image, stream=True)),
                        padding=(0, 0, 0, 2),
                        line_filters=DOCKER_LINE_NOISE,
                    )
                except DockerException as e:
                    raise MigrationExceptionInBench(
                        f"could not fetch {image}, which this host's benches need after the upgrade: {e}"
                    ) from e

    def _service_rename_services(self):
        self._rename_global_services()
        self._move_benches_directory()
        self._migrate_all_benches_files()

    @step(
        area="compose",
        order=7,
        does="rename the shared services to their engine names (mariadb, nginx-proxy)",
        changes="the shared services compose, containers, networks and volume",
        stops_benches=True,
    )
    def _rename_global_services(self):
        compose_file_manager = self.services_manager.compose_file_manager
        if not compose_file_manager.exists():
            self.logger.debug("[rename] services compose not found, skipping")
            return

        # The in-memory document was loaded at migration init, BEFORE `_refresh_proxy_log_format`
        # and `_add_proxy_fmd_mount` wrote to the same file on disk. `write_to_file` dumps this
        # document wholesale, so without re-reading first the rename silently reverts both of
        # them -- leaving the proxy with plain-text logs and every converted fragment unmounted.
        compose_file_manager.reload()

        services = compose_file_manager.yml.get("services") or {}
        if "mariadb" in services and "global-db" not in services:
            # Dev builds re-run this migration (1.0.0.dev0 sorts below 1.0.0); an
            # already-renamed install has nothing to cut over here. `_service_rename_services`
            # still calls `_migrate_all_benches_files` unconditionally after this returns, so a
            # later failure still owes this host the same stack bring-up a completed rename would.
            self.logger.debug("[rename] services already on engine names, skipping")
            self._rename_started = True
            return

        self.output.debug("Renaming the global services to their engine names (mariadb, nginx-proxy)")

        # Daemon truth for the subnets, captured while the old networks still exist: the compose
        # file cannot be trusted here on a legacy install, since it marks the networks `external`
        # and compose IGNORES ipam on an external network, so that block was free to rot.
        self._old_subnets = {
            new_key: self._daemon_subnet(old_name) for new_key, old_name in NEW_KEY_TO_OLD_NETWORK.items()
        }
        # Same window, same reason: the running proxy's address is only readable while the old
        # network still exists, and it is what every bench's `extra_hosts` already names.
        self._old_proxy_ip = self._daemon_proxy_ip()

        # Preflight: the images `_rewrite_bench_files` is about to retag every bench onto, and
        # the per-bench `compose up` that follows runs with `pull="never"` -- checked HERE,
        # before anything comes down, because `pull_bench_images`'s own check (`_start_bench`)
        # only covers benches that were already running, only warns on failure, and runs AFTER
        # the services tier (and every bench) is already down.
        self._check_bench_tier_images_pullable()

        # 1. Every bench's containers must be REMOVED: removed containers are what free
        #    the old networks, and the bench composes are about to reference new ones.
        all_benches = self.benches_manager.get_all_benches()
        # Nothing is down yet, so this is the last point a failure above (the preflight just
        # above, or anything earlier in migrate_services) still counts as a pure refusal.
        # From here on, `undo_services_migrate` owes this host a teardown's worth of rollback.
        self._rename_started = True
        with spinner(self.output, "Taking every bench down for the rename"):  # type: ignore[arg-type]
            for bench_name, compose_path in all_benches.items():
                bench = MigrationBench(bench_name, compose_path.parent, output=self.output)
                if bench.running:
                    self._was_running.add(bench_name)
                try:
                    bench.compose.down(
                        remove_orphans=True,
                        volumes=False,
                        timeout=DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS,
                        stream=False,
                    )
                except DockerException as e:
                    raise MigrationExceptionInBench(
                        f"Could not take bench {bench_name} down for the rename: {e}"
                    ) from e

        # 2. The old stack goes down with its networks (it owns them).
        with spinner(self.output, "Taking the global stack down"):  # type: ignore[arg-type]
            self.services_manager.compose.down(
                remove_orphans=True,
                volumes=False,
                timeout=DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS,
                stream=False,
            )
        for network in NETWORK_NAME_RENAMES:
            # Belt and braces: a lingering old network would collide with the new one on
            # the same subnet. Best-effort, because compose down normally removed them.
            with contextlib.suppress(Exception):
                run_command_with_exit_code(["docker", "network", "rm", network], stream=False)

        # `compose down` removes the containers it owns and reports nothing about one it does
        # not -- a container started by hand, or under a stale project name, is still writing.
        # The copy below is the volume the renamed compose reads FOREVER, so a torn one here is
        # a corrupt database that only surfaces when mariadb or a later dump trips over it.
        self._confirm_global_db_stopped(compose_file_manager)

        # 3. If the datadir is a named volume rather than a bind mount, copy it to the new
        #    name while everything is stopped -- `_copy_data_volume` itself is the guard: it
        #    no-ops when `OLD_VOLUME_CANDIDATES` names nothing, which is the ordinary Linux
        #    bind-mount shape. This used to run only `if platform.system() == "Darwin"`, on
        #    the assumption that only macOS installs ever used a named volume; a legacy
        #    install built before fm's bind-mount default (0.19.0/0.20.0 predate it) can carry
        #    one on Linux too, and skipping the copy there left the renamed compose pointing
        #    at a brand-new EMPTY volume -- which an unprivileged mariadb entrypoint cannot
        #    even initialize (`Can't create/write to file './ddl_recovery.log' (Errcode: 13
        #    "Permission denied")`), so the renamed container crash-loops forever.
        self._copy_data_volume()

        # 4. Rewrite the services compose in place (secrets, envs and user edits travel
        #    untouched), then NORMALIZE network ownership: the services compose owns the
        #    shared networks (the template shape), benches only consume them as external.
        #    Legacy installs marked them external HERE too, which left the networks with
        #    no owner at all -- nothing would recreate them after the deletion above.
        rewrite_compose_for_rename(compose_file_manager.yml)
        self._normalize_services_networks(compose_file_manager.yml)
        self._pin_proxy_ip(compose_file_manager.yml)
        compose_file_manager.yml["x-version"] = str(self.version)
        compose_file_manager.write_to_file()

        # 5. Up: recreates the networks (same subnets, new names) and both containers.
        with spinner(self.output, "Starting the renamed global stack"):  # type: ignore[arg-type]
            self._up_resolving_loaded_images(services=[], detach=True)
            MariaDBManager(
                DatabaseServerServiceInfo.import_from_compose_file("mariadb", compose_file_manager),
                compose_file_manager,
                self.services_manager.docker,
                output_handler=self.output,
            ).wait_till_db_start()

        self.output.effect("Global services renamed: mariadb, nginx-proxy")

    def _copy_data_volume(self):
        old_volume = next((name for name in OLD_VOLUME_CANDIDATES if self._volume_exists(name)), None)
        if old_volume is None:
            self.logger.debug("[rename] no old data volume found, skipping copy")
            return
        if self._volume_exists(NEW_VOLUME_NAME):
            self.output.debug(f"Data volume {NEW_VOLUME_NAME} already exists, keeping it")
            return
        with spinner(self.output, f"Copying database volume {old_volume} -> {NEW_VOLUME_NAME}"):  # type: ignore[arg-type]
            # `cp -a` preserves ownership and permissions, which mariadb checks on boot.
            # The new named volume is created by the mount itself.
            # `pull="missing"`, matching the five sibling volume helpers that shell out to
            # `docker run` directly: a container start no longer falls back to the registry, and
            # nothing has fetched `alpine:3` by the time an early-returning engine upgrade
            # reaches here, so a closed policy aborts the rename mid-step.
            self.services_manager.docker.run(
                image="alpine:3",
                volume=[f"{old_volume}:/from:ro", f"{NEW_VOLUME_NAME}:/to"],
                rm=True,
                pull="missing",
                # shlex-split into ["sh", "-c", "cp -a /from/. /to/"]; a single unsplit
                # string would be handed to docker as the binary name itself.
                command="sh -c 'cp -a /from/. /to/'",
                stream=False,
            )
        # `old_volume` holds the SAME data as NEW_VOLUME_NAME, not pre-upgrade data: the
        # engine upgrade (migrate_services runs it before this rename step -- see
        # `migrate_services`'s own comment) already rewrote it in place, so this copy is
        # forward, not a backup. Calling it "the rollback path" told an operator keeping it
        # for that reason to keep the WRONG artifact. The real way back is whatever
        # `_backup_global_db_before_upgrade` captured before the upgrade touched anything,
        # which `_engine_rollback_state.volume_backup` still names on this same run.
        rollback_state = getattr(self, "_engine_rollback_state", None)
        volume_backup = rollback_state.volume_backup if rollback_state else None
        if volume_backup is not None:
            backup_location = volume_backup["volume"] if volume_backup["tier"] == "copy" else volume_backup["path"]
            self.output.effect(
                f"Databases copied to {NEW_VOLUME_NAME}. The old volume {old_volume} holds the SAME "
                f"(already-upgraded) data and is safe to remove: docker volume rm {old_volume}. The real "
                f"way back is the pre-upgrade backup kept at {backup_location}."
            )
        else:
            self.output.effect(
                f"Databases copied to {NEW_VOLUME_NAME}. The old volume {old_volume} holds the SAME "
                f"(already-upgraded) data and is safe to remove: docker volume rm {old_volume}. No "
                "pre-upgrade backup was taken this run (--skip-db-backup, or the engine was already "
                "upgraded before this migration started), so there is no way back to the data as it "
                "was before the upgrade."
            )

    @staticmethod
    def _volume_exists(name: str) -> bool:
        try:
            run_command_with_exit_code(["docker", "volume", "inspect", name], stream=False)
        except Exception:
            return False
        return True

    def _normalize_services_networks(self, compose_data: dict) -> None:
        """Make the services compose the OWNER of the (renamed) shared networks.

        Drops `external: true` where a legacy install carried it, and writes the ipam
        subnet from the daemon capture -- the only source that could not lie, since
        compose ignores ipam on an external network and that block was free to rot.
        A pinned `ipv4_address` on the proxy stays valid: the subnet is the same one
        the daemon allocated it from.
        """
        networks = compose_data.get("networks") or {}
        for key in NETWORK_KEY_RENAMES.values():
            network = networks.get(key)
            if not isinstance(network, dict):
                continue
            network.pop("external", None)
            subnet = self._old_subnets.get(key)
            if subnet:
                network["ipam"] = {"config": [{"subnet": subnet}]}

    def _pin_proxy_ip(self, compose_data: dict) -> None:
        """Pin the proxy to the address it already holds.

        A new install writes this; an upgraded one did not, so a proxy that went down while
        anything else was starting came back on a different address while every bench's
        `extra_hosts` still named the old one -- killing server-side self-calls with public
        traffic still answering 200. Measured: the proxy moved 10.1.0.2 -> 10.1.0.9 and the
        bench's call to its own site stopped connecting.
        """
        if not self._old_proxy_ip:
            return
        proxy = (compose_data.get("services") or {}).get("nginx-proxy")
        if not isinstance(proxy, dict):
            return

        networks = proxy.get("networks")
        # Legacy installs carry the list form, which has nowhere to put an address.
        if isinstance(networks, list):
            networks = {name: None for name in networks}
            proxy["networks"] = networks
        if not isinstance(networks, dict) or FRONTEND_NETWORK_KEY not in networks:
            return

        entry = networks.get(FRONTEND_NETWORK_KEY)
        if not isinstance(entry, dict):
            entry = {}
            networks[FRONTEND_NETWORK_KEY] = entry
        entry.setdefault("ipv4_address", self._old_proxy_ip)

    @staticmethod
    def _daemon_proxy_ip() -> str | None:
        """The running proxy's address on the frontend network, under either service name."""
        for container in ("fm_nginx-proxy", "fm_global-nginx-proxy"):
            try:
                out = run_command_with_exit_code(
                    [
                        "docker",
                        "inspect",
                        "--format",
                        "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                        container,
                    ],
                    stream=False,
                )
            except Exception:
                continue
            address = "".join(out.stdout).split()  # type: ignore[union-attr]
            if address:
                return address[0]
        return None

    @staticmethod
    def _daemon_subnet(network_name: str) -> str | None:
        try:
            out = run_command_with_exit_code(
                ["docker", "network", "inspect", "--format", "{{(index .IPAM.Config 0).Subnet}}", network_name],
                stream=False,
            )
            subnet = "".join(out.stdout).strip()  # type: ignore[union-attr]
        except Exception:
            return None
        return subnet or None

    @step(
        area="benches",
        order=7,
        does="move every bench into ~/frappe/benches, the folder that replaces ~/frappe/sites",
        changes="the benches root directory, recorded deploy-dump paths in bench_config.toml, and acme.sh's saved Le_Webroot",
        undo="move the folder back; the backed-up bench_config.toml and acme.sh confs are already restored by then",
        stops_benches=True,
    )
    def _move_benches_directory(self):
        """Move every bench out of the legacy folder into the one 1.0.0 reads, while every bench
        is already down for `_rename_global_services`'s own cutover -- this adds no extra restart.

        `self.benches_dir` (and the managers built from it in `init()`) were resolved before this
        ran, either at import (the module constant's default) or against whatever was on disk at
        process start -- both stale the instant the rename below happens, which is why every step
        after this one must be handed rebuilt managers rather than resolving the path again itself.
        """
        old_dir = CLI_LEGACY_BENCHES_DIRECTORY
        new_dir = CLI_DIR / BENCHES_DIRNAME

        if not old_dir.is_dir():
            # Nothing at the legacy name: already on the new layout (a dev re-run, or a host
            # `_rename_global_services` just found already renamed), or a fresh host that never
            # created a bench. Either way `self.benches_dir` already resolved to the right place.
            return

        old_prefix = str(old_dir)
        new_prefix = str(new_dir)

        if new_dir.is_dir():
            self._merge_benches_directories(old_dir, new_dir)
        else:
            new_dir.parent.mkdir(parents=True, exist_ok=True)
            old_dir.rename(new_dir)
        self._benches_moved = True

        self.benches_dir = new_dir
        self.benches_manager = MigrationBenches(new_dir)
        self.backup_manager.benches_dir = new_dir
        self._repoint_backups(old_prefix, new_prefix)

        for bench_name, compose_path in self.benches_manager.get_all_benches().items():
            self._rewrite_bench_config_prefix(compose_path.parent, bench_name, old_prefix, new_prefix)
        self._rewrite_acmesh_webroot_prefix(old_prefix, new_prefix)

        self.output.effect(f"Moved benches: {old_dir} -> {new_dir}")

    def _merge_benches_directories(self, old_dir: Path, new_dir: Path) -> None:
        """Resume a move a previous run died in the middle of: move every bench still under
        `old_dir` across, trusting `new_dir`'s copy and discarding the leftover when a name
        exists in both and they are byte-identical, refusing instead of overwriting otherwise.
        """
        for entry in sorted(old_dir.iterdir()):
            target = new_dir / entry.name
            if not target.exists():
                entry.rename(target)
                continue
            if entry.is_dir() and target.is_dir() and _bench_dirs_identical(entry, target):
                shutil.rmtree(entry)
                continue
            raise FrappeManagerException(
                f"Cannot resume moving benches into {new_dir}: {entry} and {target} both exist "
                "with different contents. Resolve which copy is correct, remove the other, then "
                "re-run 'fmx services migrate'."
            )
        old_dir.rmdir()

    def _repoint_backups(self, old_prefix: str, new_prefix: str) -> None:
        """Every backup taken BEFORE the move recorded absolute paths under the legacy folder --
        both the live file it came from and, for bench-scoped backups, the copy itself, which
        lives inside the bench and travelled with it. Left alone, the rollback's restore loop
        looks for copies that are no longer at that path and writes survivors back under the
        legacy name, recreating the folder this step just emptied -- which then makes the undo's
        own move back refuse, stranding the host between layouts.
        """
        for backup in self.backup_manager.backups:
            for attr in ("src", "dest", "real_dest", "bench_path"):
                current = getattr(backup, attr, None)
                if current is None:
                    continue
                text = str(current)
                if text == old_prefix or text.startswith(old_prefix + os.sep):
                    setattr(backup, attr, Path(new_prefix + text[len(old_prefix) :]))

    def _rewrite_bench_config_prefix(self, bench_path: Path, bench_name: str, old_prefix: str, new_prefix: str) -> None:
        config_path = bench_path / "bench_config.toml"
        if not config_path.exists():
            return
        doc = tomlkit.parse(config_path.read_text())
        if not _rewrite_prefixed_strings(doc, old_prefix, new_prefix):
            return
        self.backup_manager.backup(config_path, bench_name=bench_name)
        toml_document.save(config_path, doc)
        self.output.info(f"Rewrote recorded paths under {old_prefix} in {bench_name}'s bench_config.toml")

    def _rewrite_acmesh_webroot_prefix(self, old_prefix: str, new_prefix: str) -> None:
        """Rewrite `Le_Webroot` in every acme.sh per-certificate conf that still names the old
        bench path. These live under the SERVICES directory, never moved by the rename above --
        only their content can still name the old bench path.
        """
        acmesh_home = CLI_SERVICES_DIRECTORY / "nginx-proxy" / "ssl" / "acmesh" / ".acme.sh"
        if not acmesh_home.is_dir():
            return
        for conf_path in sorted(acmesh_home.glob("*/*.conf")):
            text = conf_path.read_text()
            rewritten = _rewrite_acmesh_webroot_text(text, old_prefix, new_prefix)
            if rewritten is None:
                continue
            self.backup_manager.backup(conf_path)
            conf_path.write_text(rewritten)
            self.output.info(f"Rewrote Le_Webroot in {conf_path}")

    def _undo_move_benches_directory(self) -> None:
        """Move ~/frappe/benches back to ~/frappe/sites.

        Guarded by `_benches_moved`: a no-op forward pass (already on the new layout, nothing to
        move) leaves nothing here to undo. The generic restore loop in `down()` already put every
        backed-up bench_config.toml and acme.sh conf back to its pre-rewrite content, at its
        (still NEW) path, before `undo_services_migrate` reaches this -- moving the directory back
        here carries that already-reverted content straight along with it, so no content rewrite
        needs reversing by hand.
        """
        if not getattr(self, "_benches_moved", False):
            return

        old_dir = CLI_LEGACY_BENCHES_DIRECTORY
        new_dir = CLI_DIR / BENCHES_DIRNAME

        if old_dir.exists():
            self.output.warning(
                f"Could not move {new_dir} back to {old_dir}: {old_dir} already exists. "
                f"Benches are still at {new_dir}; move them back by hand."
            )
            self.rollback_incomplete.append(f"{new_dir} (not moved back to {old_dir})")
            return
        if not new_dir.is_dir():
            return

        try:
            new_dir.rename(old_dir)
        except OSError as e:
            self.output.warning(f"Could not move {new_dir} back to {old_dir} ({e}).")
            self.rollback_incomplete.append(f"{new_dir} (not moved back to {old_dir})")
            return

        self.benches_dir = old_dir
        self.benches_manager = MigrationBenches(old_dir)
        self.backup_manager.benches_dir = old_dir
        self.rollback_reverted.append(f"{new_dir} moved back to {old_dir}")

    @step(
        area="benches",
        order=8,
        does="retag and rewrite every bench onto the renamed services, starting ones that were running",
    )
    def _migrate_all_benches_files(self):
        for bench_name, compose_path in self.benches_manager.get_all_benches().items():
            bench = MigrationBench(bench_name, compose_path.parent, output=self.output)
            self._rewrite_bench_files(bench)
            if bench_name in self._was_running:
                self._start_bench(bench)

    def _bench_extra_hosts(self, bench: MigrationBench) -> list[str]:
        """`<domain>:<proxy ip>` for every domain this bench serves, empty when the proxy has no
        address yet. Read live from docker, never cached: a recreated proxy moves."""
        from frappe_manager.site_manager.modules.bench_docker import get_proxy_ip_on_frontend

        proxy_ip = get_proxy_ip_on_frontend()
        if not proxy_ip:
            return []

        config_path = bench.path / "bench_config.toml"
        domains: list[str] = []
        if config_path.exists():
            with contextlib.suppress(Exception):
                doc = tomlkit.parse(config_path.read_text())
                for site_name, site in (doc.get("sites") or {}).items():
                    domains.append(str(site_name))
                    domains.extend(str(alias) for alias in (site.get("alias_domains") or []))
        if not domains:
            domains = [bench.name]

        return [f"{domain}:{proxy_ip}" for domain in dict.fromkeys(domains)]

    def _rewrite_bench_files(self, bench: MigrationBench) -> bool:
        extra_hosts = self._bench_extra_hosts(bench)
        changed_any = False
        self._images_retagged = False
        for compose_name in ("docker-compose.yml", "docker-compose.workers.yml", "docker-compose.admin-tools.yml"):
            compose_path = bench.path / compose_name
            if not compose_path.exists():
                continue
            # docker-compose.yml is backed up by bench_basic_backup for targeted benches;
            # the sweep over ALL benches backs up everything it is about to touch itself.
            self.backup_manager.backup(compose_path, bench_name=bench.name)
            yaml = YAML()
            yaml.preserve_quotes = True
            compose_data = yaml.load(compose_path.read_text())
            if not compose_data:
                continue
            renamed = rewrite_compose_for_rename(compose_data)
            # In the SAME pass as the rename, after the backup above: nothing else moves a
            # bench off the 0.20.0 images, so without this a migrated bench runs 0.20.0
            # containers while fm reports 1.0.0.
            retagged = self.retag_fm_images(compose_data.get("services", {}), f"{bench.name}'s {compose_name}")
            self._images_retagged |= retagged
            aliased = _add_site_network_aliases(compose_data.get("services", {}))
            attached = compose_name != "docker-compose.admin-tools.yml" and _attach_frontend_network(
                compose_data, extra_hosts
            )
            if renamed or retagged or aliased or attached:
                compose_data["x-version"] = str(self.version)
                with compose_path.open("w") as f:
                    yaml.dump(compose_data, f)
                changed_any = True

        changed_any |= self._rewrite_db_hosts(bench)

        if changed_any:
            self.output.info(f"Renamed shared services in {bench.name}'s compose and site configs")

        # Reported separately, and deliberately not folded into `changed_any`: this is the
        # telemetry table rename, not the shared-service rename, and it prints its own line.
        self._rewrite_telemetry_table(bench)
        return changed_any

    def _rewrite_db_hosts(self, bench: MigrationBench) -> bool:
        """`db_host: global-db` -> `mariadb`, in every site config and the legacy common
        fallback. Only the exact shared-service value is touched: an external endpoint
        (RDS, a DNS name, an IP) is someone else's server and stays exactly as written.
        """
        import json

        changed = False
        sites_dir = host_bench_dir(bench.path) / "sites"
        candidates = [sites_dir / "common_site_config.json"]
        if sites_dir.exists():
            candidates += sorted(p / "site_config.json" for p in sites_dir.iterdir() if p.is_dir())
        for config_path in candidates:
            if not config_path.is_file():
                continue
            try:
                config = json.loads(config_path.read_text())
            except ValueError:
                self.output.warning(f"{bench.name}: {config_path.name} is not valid JSON, leaving it untouched")
                continue
            if config.get("db_host") == "global-db":
                self.backup_manager.backup(config_path, bench_name=bench.name)
                config["db_host"] = "mariadb"
                config_path.write_text(json.dumps(config, indent=1, sort_keys=True))
                changed = True
        return changed

    def _rewrite_telemetry_table(self, bench: MigrationBench) -> bool:
        """Carry NewRelic settings to `[telemetry.newrelic]`, from BOTH earlier shapes.

        Two hops land here because the first one never shipped with a migration:

        * v0.19.0 wrote flat `newrelic_enabled` / `newrelic_license_key` at the top level;
        * the 0.20/0.21 development line moved them to `[monitoring.newrelic]` and the reader
          stopped understanding the flat keys, WITHOUT a migration to carry them over.

        `BenchConfig` is `extra="allow"`, so the orphaned keys neither raised nor were read:
        every bench that was reporting to NewRelic silently stopped on upgrade, with no error
        and nothing in the output. That is the same failure this cycle fixed in
        `fm telemetry disable` (an omitted env var read as a retained one), arriving by the
        upgrade path instead.

        The old keys are DELETED, not left beside the new table: writers merge and never strip
        (`save_dict_to_file`), so anything left here would outlive every later write and the
        next reader to grow a compatibility branch would find two disagreeing sources.
        """
        config_path = bench.path / "bench_config.toml"
        if not config_path.is_file():
            return False

        doc = tomlkit.parse(config_path.read_text())

        legacy_table = doc.get("monitoring")
        flat_enabled = doc.get("newrelic_enabled")
        flat_key = doc.get("newrelic_license_key")
        if legacy_table is None and flat_enabled is None and flat_key is None:
            return False

        self.backup_manager.backup(config_path, bench_name=bench.name)

        telemetry = doc.get("telemetry")
        if telemetry is None:
            telemetry = tomlkit.table()
            doc["telemetry"] = telemetry

        if legacy_table is not None:
            # Every provider sub-table moves, not just newrelic: `[monitoring]` is extra="allow",
            # so a hand-written sibling is a thing a user could already have.
            for provider, table in dict(cast("dict[str, Any]", legacy_table)).items():
                if provider not in telemetry:
                    telemetry[provider] = table
            del doc["monitoring"]

        if (flat_enabled is not None or flat_key is not None) and "newrelic" not in telemetry:
            newrelic = tomlkit.table()
            newrelic["enabled"] = bool(flat_enabled) if flat_enabled is not None else False
            if flat_key is not None:
                newrelic["license_key"] = flat_key
            telemetry["newrelic"] = newrelic

        for stale in ("newrelic_enabled", "newrelic_license_key"):
            if stale in doc:
                del doc[stale]

        toml_document.save(config_path, doc)
        # `\[` is required: `output.print` interprets rich markup, and `[telemetry.newrelic]` is
        # shaped exactly like a style tag, so an unescaped one renders as nothing.
        self.output.info(f"Moved {bench.name}'s NewRelic settings to \\[telemetry.newrelic]")
        return True

    def _start_bench(self, bench: MigrationBench, *, verify_externally: bool = True) -> bool:
        """Bring a previously-running bench back on the renamed networks. Best-effort
        with a loud report: the cutover itself is complete at this point, and failing
        the whole migration because one bench would not start would roll back every
        other bench's working state. Returns whether its containers actually came back up --
        never answering within the wait is reported (see `_wait_bench_answers`) but still
        counts as reverted, since "up" and "answering yet" are different claims and only the
        first is this method's own responsibility.

        `verify_externally=False` skips the proxy-facing wait below: measured on real multi-site
        CI runs (case M15), it always burns its full 90s there and never once succeeds, because
        `_republish_site_map` is about to recreate this bench's frappe/nginx a second time and
        reload the proxy again -- nothing before that second recreate can make the proxy route
        here, so no deadline placed before it would ever return early. The caller passes False
        exactly when `_republish_site_map` is pending for this bench.
        """
        # The nginx entrypoint renders `conf.d/default.conf` once, when it is missing, and
        # never again -- so whichever image this call is about to bring up (a freshly
        # retagged one going forward, the reverted OLD one on a rollback) must find it
        # missing, or nginx keeps serving whatever the PREVIOUS image's entrypoint wrote.
        # Every caller of `_start_bench` takes the bench down first, so this never races a
        # running nginx; it just deletes, and the `compose up` below renders it fresh against
        # whichever compose is actually on disk right now.
        #
        # Without this: `_migrate_all_benches_files` restarts the bench onto the NEW image
        # here, whose entrypoint renders a default.conf that resolves `frappe-site` (the
        # site-network alias `_add_site_network_aliases` just added) -- untracked by the
        # backup manager, since no fm code touched the file. `fmx services migrate` migrates
        # the services tier only and never reaches `_admin_tools_and_config_bench` (the
        # bench-tier step that normally owns this file's backup), so a rollback after this
        # point restores the compose and networks to their OLD shape -- dropping the
        # `frappe-site` alias nothing else ever created -- but has no backup to put this file
        # back with. The OLD image's entrypoint then finds a default.conf that is not missing
        # and leaves it exactly as regenerated by the NEW image: nginx is up and answering,
        # but its upstream name resolves nothing on the restored network, and the bench 502s
        # with no further event ever going to retry it.
        self._refresh_nginx_default_conf(bench)

        # `up` below runs with pull="never", so a bench whose images were just re-tagged has
        # nothing local to start from. Only when the re-tag actually moved, so a re-run cannot
        # fail on a transient registry error.
        if getattr(self, "_images_retagged", False):
            try:
                self.pull_bench_images(bench)
            except Exception as e:
                self.output.warning(f"Could not pull {bench.name}'s new images ({e}); start may fail")

        try:
            with spinner(self.output, f"Starting {bench.name}"):  # type: ignore[arg-type]
                for compose_name in (
                    "docker-compose.yml",
                    "docker-compose.workers.yml",
                    "docker-compose.admin-tools.yml",
                ):
                    compose_path = bench.path / compose_name
                    if not compose_path.exists():
                        continue
                    client = DockerClient(compose_file_path=compose_path)
                    assert client.compose is not None
                    if compose_name == "docker-compose.admin-tools.yml":
                        # Admin tools run independent of the bench's own up/down state --
                        # `services=[]` below would start every service in the file, turning a
                        # tool an operator switched off back on. Only what is already running
                        # gets reconciled.
                        running = self._running_services(compose_path)
                        if not running:
                            continue
                        # `pull_bench_images` covers the main compose only, and this file was just
                        # re-pointed at adminer:5, which a 0.20.0 host has never fetched. With
                        # `pull="never"` below, a host without it cached comes back with its
                        # database console and mail catcher down.
                        # The failure is suppressed as best-effort, but a HANG is not a failure:
                        # bounded so the suppress actually gets a chance to run instead of
                        # blocking the rollback's bench restart forever behind a wedged pull.
                        with contextlib.suppress(Exception):
                            client.compose.pull(stream=False, exec_timeout=ADMIN_TOOLS_PULL_EXEC_TIMEOUT_SECONDS)
                        try:
                            client.compose.up(services=running, detach=True, pull="never", stream=False)
                        except DockerException as e:
                            # Caught HERE, not by the `except` below: admin tools is a bonus
                            # reconcile on top of the bench itself. The e2e rollback drill (M3)
                            # found this exact failure reported as "migprod.localhost (did not
                            # come back up)" after its main and worker containers had ALREADY
                            # come up -- only the admin-tools `up` had failed.
                            self.output.warning(
                                f"{bench.name}: admin tools did not come back up ({e}); "
                                f"start them with: docker compose -f {compose_path} up -d"
                            )
                            self.rollback_incomplete.append(f"{bench.name} admin tools (did not come back up)")
                        continue
                    client.compose.up(services=[], detach=True, pull="never", stream=False)
        except DockerException as e:
            self.output.warning(
                f"{bench.name} was renamed but did not come back up ({e}); start it with: fmx start {bench.name}"
            )
            self.rollback_incomplete.append(f"{bench.name} (did not come back up)")
            return False

        # The proxy's own upstream can still name a container that no longer exists at the
        # address it resolved before this bench went down, and docker-gen's own event-driven
        # re-render is not fast enough to trust: `_wait_bench_answers` below has its own
        # deadline, and a reload issued only once everything is already started -- the OLD
        # placement, at the tail of `_start_restored_global_stack` -- means that deadline is
        # spent entirely against a proxy that was never told anything changed. Kicking it HERE,
        # before the wait, is what lets the wait actually observe the bench instead of timing
        # out against a stale render every single time.
        try:
            self._reload_proxy()
        except DockerException as e:
            self.output.warning(f"Could not reload the global proxy for {bench.name} ({e}); it may answer stale routes.")
            self.rollback_incomplete.append("the global proxy (not reloaded; may answer stale routes)")

        if not verify_externally:
            self.rollback_reverted.append(bench.name)
            return True

        if self._wait_bench_answers(bench):
            self.rollback_reverted.append(bench.name)
            return True
        # Containers up and the proxy reloaded are both already confirmed by this point --
        # "not answering" only means gunicorn has not finished booting yet, a materially
        # weaker claim than "could not be restored" (reserved for a bench whose containers
        # never came back at all, above). `_wait_bench_answers` already warned; recording it
        # as reverted keeps the rollback's final line from escalating "give it a moment" into
        # a failure the operator has to act on.
        self.rollback_reverted.append(f"{bench.name} (up, not yet answering)")
        return True

    def _wait_bench_answers(self, bench: MigrationBench, deadline_seconds: int = 90) -> bool:
        """A bench's containers being up is not the bench answering: gunicorn still has to boot and
        the proxy has to re-resolve the new address. Returning before that makes a rollback's
        'the host is back' claim true of docker and false of every visitor.
        """
        import http.client

        domains = [host.split(":", 1)[0] for host in self._bench_extra_hosts(bench)] or [bench.name]
        domain = domains[0]
        end = time.time() + deadline_seconds
        while time.time() < end:
            try:
                conn = http.client.HTTPConnection("127.0.0.1", 80, timeout=5)
                conn.request("GET", "/", headers={"Host": domain})
                if conn.getresponse().status < 500:
                    return True
            except Exception:
                pass
            finally:
                with contextlib.suppress(Exception):
                    conn.close()
            time.sleep(2)
        # `domain` repeats `bench.name` for the common single-site case; naming it again reads
        # as the bench answering twice over instead of once.
        where = f" ({domain})" if domain != bench.name else ""
        self.output.warning(
            f"{bench.name} is up{where} but did not answer within {deadline_seconds}s; give it a "
            f"moment, then check with: fmx info {bench.name}"
        )
        return False

    def _undo_service_rename_services(self):
        """Put the files and networks back after the framework restored the backed-up files.

        Restores STATE ONLY -- nothing here is started. The services compose is additionally
        restored EXPLICITLY (the same defense `_undo_admin_tools_and_config_services` carries):
        the framework's restore loop is not something this rollback can afford to assume ran
        first. The named-volume data needs nothing -- the old volume was never touched. On a
        legacy install the restored compose declares the networks `external`, so nothing would recreate
        them on up: they are recreated here from the subnets captured before deletion.

        Starting anything -- the global stack, the benches that were running -- is deliberately
        NOT this function's job: `undo_services_migrate` only does that last, via
        `_start_restored_global_stack`, once `_undo_admin_tools_and_config_services` has had its
        turn to roll the engine datadir back. Starting here, before the datadir rollback runs,
        is what used to make the old engine's first start happen against the still-upgraded
        files -- a start it refuses -- with nothing left afterwards to retry it.
        """
        # Mirrors the forward rename's own first step: a bench can be running again by the time
        # a rollback reaches here (the services migration restarts benches it took down for its
        # own cutover), and its containers stay attached to the RENAMED networks until something
        # removes them. The old-named networks below are recreated on the SAME subnet the renamed
        # ones hold -- subnets travel unchanged through the rename -- so docker refuses to create
        # one while a bench container still occupies that subnet under the other name. Best-
        # effort: one bench that will not go down does not stop the rest of the rollback, though
        # its own leftover attachment may still make the network recreation below fail behind it.
        for bench_name, compose_path in self.benches_manager.get_all_benches().items():
            bench = MigrationBench(bench_name, compose_path.parent, output=self.output)
            if not bench.running:
                continue
            try:
                bench.compose.down(
                    remove_orphans=True, volumes=False, timeout=DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS, stream=False
                )
            except DockerException as e:
                self.logger.exception(f"[rename-rollback] could not take {bench_name} down ahead of network rollback")
                # Logged above for the record, but a bench stuck on the renamed network is
                # exactly what leaves the proxy unreachable from the restored one -- the
                # operator needs this on screen, not only in a log file nobody is tailing.
                self.output.warning(
                    f"Could not take {bench_name} down ahead of the network rollback ({e}); "
                    "it may still hold the renamed network open."
                )

        try:
            self.services_manager.compose.down(
                remove_orphans=True, volumes=False, timeout=DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS, stream=False
            )
        except DockerException as e:
            self.logger.exception("[rename-rollback] down of the renamed stack failed")
            self.output.warning(
                f"Could not take the renamed global stack down ({e}); the restored proxy may not start cleanly."
            )
        for network in NETWORK_NAME_RENAMES.values():
            try:
                run_command_with_exit_code(["docker", "network", "rm", network], stream=False)
            except Exception as e:
                # Best-effort and routine on a re-run (the network may already be gone), but a
                # surviving attachment here is what makes the subnet collide with the one
                # `_recreate_external_networks` is about to create below -- worth a line, not
                # a silent pass.
                self.logger.debug(f"[rename-rollback] network rm {network}: {e}")

        compose_path = self.services_manager.compose_file_manager.compose_path
        for backup in self.backup_manager.backups:
            if backup.src == compose_path:
                self._restore_and_track(backup, "the services compose file")
                break

        self._recreate_external_networks(compose_path)
        # Every bench this loop just took down is still physically at the NEW path -- moving
        # the directory back here, after they are stopped, mirrors the forward move's own
        # invariant (nothing moves while a bench's containers are still attached to it).
        self._undo_move_benches_directory()

    def _start_restored_global_stack(self):
        """Bring the restored global stack, and any bench that was running before the cutover,
        back up. Called LAST, from `undo_services_migrate`, after `_undo_admin_tools_and_config_services`
        has already rolled the engine datadir back (or confirmed there was nothing to roll back):
        by this point the compose file on disk and the datadir it points at agree, so this start
        is the old engine's first attempt against data it can actually read, not a race against
        a datadir rollback that has not happened yet.

        Fatal, not a warning: the whole point of a rollback is a host that serves again, and one
        that ends with the stack down has not delivered that, no matter how clean the file and
        datadir restores were. The operator is told exactly where things stand rather than being
        handed a "Rollback complete." over a dead host.
        """
        compose_path = self.services_manager.compose_file_manager.compose_path
        try:
            self._up_resolving_loaded_images(services=[], detach=True, stream=False)
        except DockerException as e:
            self.rollback_incomplete.append("the global stack (would not start)")
            raise TerminalRollbackFailure(
                f"The datadir and {compose_path} are restored, but the global stack would not "
                f"start ({e}). Check docker, then run 'fmx services start all'."
            ) from e

        for bench_name in self._was_running:
            # `self.benches_dir`, not the module constant: `_undo_move_benches_directory` may
            # have just moved the folder back, which the constant (resolved once at process
            # start) would never see.
            bench_path = self.benches_dir / bench_name
            if (bench_path / "docker-compose.yml").exists():
                self._start_bench(MigrationBench(bench_name, bench_path, output=self.output))

        # The proxy's own upstream can still point at a container that no longer exists: the
        # engine datadir rollback and the bench restarts above both recreate containers, and the
        # proxy does not re-resolve a new address on its own the way bench nginx's upstream
        # resolver does. Without this, a rollback reports success while every bench it just
        # brought back up answers 502 through the one route visitors actually use.
        try:
            self._reload_proxy()
        except DockerException as e:
            self.output.warning(
                f"Could not reload the global proxy after the rollback ({e}); it may still be serving stale routes."
            )
            self.rollback_incomplete.append("the global proxy (not reloaded; may serve stale routes)")

    def _recreate_external_networks(self, compose_path) -> None:
        """Recreate networks a restored legacy compose expects to pre-exist."""
        try:
            yaml = YAML()
            networks = (yaml.load(compose_path.read_text()) or {}).get("networks") or {}
        except Exception:
            return
        for key, network in networks.items():
            if not (isinstance(network, dict) and network.get("external") and network.get("name")):
                continue
            cmd = ["docker", "network", "create"]
            subnet = self._old_subnets.get(NETWORK_KEY_RENAMES.get(key, key))
            if subnet:
                cmd += ["--subnet", subnet]
            try:
                run_command_with_exit_code([*cmd, network["name"]], stream=False)
                self.rollback_reverted.append(f"docker network {network['name']}")
            except Exception as e:
                # "already exists" is the ordinary case on a re-run and is not a problem; docker
                # exits non-zero for it just the same. Warning on it would cry wolf in the one
                # place an operator most needs to trust the message.
                if "already exists" in str(e):
                    self.logger.debug(f"network {network['name']} already present: {e}")
                    continue
                # Otherwise this matters: the path ends by printing "Rollback complete.", and a
                # network that is genuinely missing stops every bench on the host from starting.
                self.output.warning(
                    f"Rollback could not recreate the {network['name']} network ({e}); "
                    "benches will not start until it exists."
                )
                self.rollback_incomplete.append(f"docker network {network['name']} (not recreated)")
