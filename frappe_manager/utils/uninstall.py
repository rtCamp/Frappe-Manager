"""Planning for `fm self uninstall`: everything fm put on this host, and what removes it.

Planning is separated from execution so the printed plan and the deletions are the same list,
the way `fm prune` and `fm delete` already work. A teardown that discovers its targets while
deleting them cannot show an operator what they are about to lose.
"""

import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from frappe_manager import (
    BAKED_LABEL,
    CLI_BENCH_CONFIG_FILE_NAME,
    CLI_BENCHES_DIRECTORY,
    CLI_CACHE_PATH,
    CLI_DIR,
    CLI_SERVICES_DIRECTORY,
    FM_IMAGE_PREFIX,
)
from frappe_manager.ssl_manager.trust_store_manager import TrustStoreEntry, TrustStoreManager
from frappe_manager.utils.prune import dir_size, rollback_volume_timestamp

# fm's images are knowable, not guessable: the compose TEMPLATES name every image it pulls
# (utils/site.py:get_all_docker_images, the same set the first-install prefetch warms), and the
# containers on this host name the tags actually in use, which is what catches an image an older
# fm pulled under a tag this version no longer mentions. Anything still backing a container fm is
# NOT removing is left alone and reported: that container belongs to something else on this host.

GLOBAL_CONTAINERS = (
    "fm_mariadb",
    "fm_postgres",
    "fm_nginx-proxy",
    # Pre-1.0.0 names (migrate_1_0_0.CONTAINER_RENAMES), kept here for the same reason
    # LEGACY_GLOBAL_DB_VOLUMES exists below: a host still on 0.19.0/0.20.0, or one a migration's
    # rollback put back, never had these renamed, so a plan built only from the new names left
    # them running and reported "fmx's state is gone from this host" over them.
    "fm_global-db",
    "fm_global-nginx-proxy",
)
GLOBAL_NETWORKS = (
    "fm-frontend-network",
    "fm-backend-network",
    # Pre-1.0.0 names (migrate_1_0_0.NETWORK_NAME_RENAMES), same reason as above.
    "fm-global-frontend-network",
    "fm-global-backend-network",
)
# Only the macOS services template uses named volumes; the Linux one bind-mounts under
# CLI_SERVICES_DIRECTORY, where the path half of the plan already covers it.
GLOBAL_VOLUMES = ("fm-mariadb-data", "fm-postgres-data")
# The pre-1.0.0 volume name, kept in place by the rename migration itself as the rollback path
# for a database it had not yet copied anywhere else (migrate_1_0_0.py's OLD_VOLUME_CANDIDATES)
# -- both spellings, since which one the daemon holds depends on whether a bind mount was ever
# converted to a volume before the rename ran.
LEGACY_GLOBAL_DB_VOLUMES = ("services_fm-global-db-data", "fm-global-db-data")

# Every per-bench object is named `fm__<bench>__…` (utils/helpers.py:get_container_name_prefix).
BENCH_OBJECT_PREFIX = "fm__"


class Scope(str, Enum):
    benches = "benches"
    services = "services"
    host = "host"
    trust = "trust"


def _needs_sudo(path: Path) -> bool:
    """A directory fmx cannot write cannot be emptied: rmtree stops at the first unlink. Bind
    mounts the containers created are root-owned -- nginx-proxy's cache, mariadb's datadir."""
    if not path.is_dir():
        return not os.access(path.parent, os.W_OK | os.X_OK)
    if not os.access(path, os.W_OK | os.X_OK):
        return True
    for root, dirs, _ in os.walk(path):
        for name in dirs:
            child = Path(root, name)
            if not child.is_symlink() and not os.access(child, os.W_OK | os.X_OK):
                return True
    return False


@dataclass(frozen=True)
class PathEntry:
    path: Path
    size: int
    privileged: bool = False


@dataclass
class TeardownPlan:
    benches: list[str] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    containers: list[str] = field(default_factory=list)
    networks: list[str] = field(default_factory=list)
    volumes: list[str] = field(default_factory=list)
    # Engine-upgrade rollback-ladder copies and the pre-1.0.0 legacy volume: shown apart from
    # `volumes` so the plan says WHY a multi-GB entry is there rather than just naming it.
    rollback_volumes: list[str] = field(default_factory=list)
    legacy_volumes: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    images_in_use: list[tuple[str, str]] = field(default_factory=list)
    networks_in_use: list[tuple[str, list[str]]] = field(default_factory=list)
    paths: list[PathEntry] = field(default_factory=list)
    trust: list[TrustStoreEntry] = field(default_factory=list)

    @property
    def total_size(self) -> int:
        return sum(entry.size for entry in self.paths)

    def is_empty(self) -> bool:
        return not any(
            (
                self.containers,
                self.networks,
                self.volumes,
                self.rollback_volumes,
                self.legacy_volumes,
                self.images,
                self.paths,
                self.trust,
            )
        )


def bench_names() -> tuple[list[str], list[str]]:
    """(benches, incomplete): directories with a config, and directories without one.

    A directory with no bench_config.toml is what a failed `fm create` leaves; it is still fm's
    to remove, but it is not a bench and must not be counted as one in the plan.
    """
    if not CLI_BENCHES_DIRECTORY.exists():
        return [], []

    complete, incomplete = [], []
    for path in sorted(CLI_BENCHES_DIRECTORY.iterdir()):
        if not path.is_dir():
            continue
        (complete if (path / CLI_BENCH_CONFIG_FILE_NAME).exists() else incomplete).append(path.name)
    return complete, incomplete


def _host_paths(keep_backups: bool) -> list[Path]:
    """Everything under CLI_DIR that is neither a bench nor the services tier, plus the cache."""
    paths = []
    for path in sorted(CLI_DIR.iterdir()) if CLI_DIR.exists() else []:
        if path in (CLI_BENCHES_DIRECTORY, CLI_SERVICES_DIRECTORY):
            continue
        if keep_backups and path.name == "backups":
            continue
        paths.append(path)
    if CLI_CACHE_PATH.exists():
        paths.append(CLI_CACHE_PATH)
    return paths


def _bench_paths(benches: list[str], incomplete: list[str]) -> list[PathEntry]:
    """Each bench directory, then the sites directory itself.

    The root is a target in its own right, not the sum of its benches: `bench_names` skips
    non-directories, so a stray file beside the benches is planned by nobody, and leaving an
    empty `sites/` behind also keeps CLI_DIR non-empty, which is what stopped fm's home from
    being removed at the end of a full teardown. Its size is the residue, so the totals still add up.
    """
    if not CLI_BENCHES_DIRECTORY.exists():
        return []

    entries = [
        PathEntry(
            CLI_BENCHES_DIRECTORY / name,
            dir_size(CLI_BENCHES_DIRECTORY / name),
            _needs_sudo(CLI_BENCHES_DIRECTORY / name),
        )
        for name in benches + incomplete
    ]
    # The residue is everything in the folder that is NOT one of the benches above. Summing the
    # siblings rather than re-measuring the whole folder: `dir_size(CLI_BENCHES_DIRECTORY)` walks
    # every byte of every bench a second time, which on a multi-GB host doubled the longest wait
    # in the teardown plan for a number already known.
    counted = {entry.path for entry in entries}
    residue = sum(
        dir_size(child) if child.is_dir() else child.stat().st_size
        for child in CLI_BENCHES_DIRECTORY.iterdir()
        if child not in counted
    )
    entries.append(PathEntry(CLI_BENCHES_DIRECTORY, max(residue, 0), _needs_sudo(CLI_BENCHES_DIRECTORY)))
    return entries


def plan_teardown(docker, scopes: set[Scope], *, keep_backups: bool, include_images: bool) -> TeardownPlan:
    """What a teardown of `scopes` would remove, read from disk and from docker.

    `docker` is a DockerClient; None when the daemon could not be reached, in which case the
    docker half of the plan is empty and the filesystem half still stands. Losing the daemon must
    not make the command refuse: the files are the larger, more private half of what fm leaves.
    """
    plan = TeardownPlan()
    benches, incomplete = bench_names()

    if Scope.benches in scopes:
        plan.benches = benches
        plan.incomplete = incomplete
        if docker is not None:
            plan.containers += docker.container_names(BENCH_OBJECT_PREFIX)
            # Prefix scan, not a name built from `benches`: a bench whose directory is already
            # gone still owns its network and volumes, and those are what strand docker's address
            # pool and disk with nothing left on disk to name them.
            plan.networks += sorted(n for n in docker.network_ls() if n.startswith(BENCH_OBJECT_PREFIX))
            plan.volumes += sorted(v for v in docker.volume_ls() if v.startswith(BENCH_OBJECT_PREFIX))
            known_benches = set(benches) | set(_bench_names_from_containers(plan.containers))
            bench_dirs = [str(CLI_BENCHES_DIRECTORY / name) for name in known_benches]
            plan.containers += leaked_run_containers(docker, bench_dirs, known=set(plan.containers))
        plan.paths += _bench_paths(benches, incomplete)

    if Scope.services in scopes:
        if docker is not None:
            existing = set(docker.container_names("fm_"))
            plan.containers += [name for name in GLOBAL_CONTAINERS if name in existing]
            networks = set(docker.network_ls())
            for name in GLOBAL_NETWORKS:
                if name not in networks:
                    continue
                attached = _network_attached_containers(docker, name)
                remaining = sorted(n for n in attached if n not in plan.containers)
                if remaining:
                    # A bench's app/worker/scheduler containers are still plugged into the shared
                    # network; `docker network rm` would refuse (benign) and a teardown that tried
                    # anyway would exit 1 for a tier that never claimed to own benches. Removing
                    # this network is whichever teardown removes the LAST container on it --
                    # often `--only benches`, run afterward, or a combined `--only benches --only
                    # services` in one call where `plan.containers` already covers both.
                    plan.networks_in_use.append((name, _bench_names_from_containers(remaining)))
                else:
                    plan.networks.append(name)
            volumes = set(docker.volume_ls())
            plan.volumes += [name for name in GLOBAL_VOLUMES if name in volumes]
            plan.rollback_volumes = sorted(v for v in volumes if rollback_volume_timestamp(v) is not None)
            plan.legacy_volumes = sorted(v for v in LEGACY_GLOBAL_DB_VOLUMES if v in volumes)
            plan.containers += leaked_run_containers(
                docker, [str(CLI_SERVICES_DIRECTORY)], known=set(plan.containers)
            )
        if CLI_SERVICES_DIRECTORY.exists():
            plan.paths.append(
                PathEntry(CLI_SERVICES_DIRECTORY, dir_size(CLI_SERVICES_DIRECTORY), _needs_sudo(CLI_SERVICES_DIRECTORY))
            )

    if Scope.host in scopes:
        plan.paths += [
            PathEntry(path, dir_size(path) if path.is_dir() else path.stat().st_size, _needs_sudo(path))
            for path in _host_paths(keep_backups)
        ]
        if docker is not None:
            # Random suffix, no bench or services tie: `create_temp_container`'s own default
            # name (docker_client.py) is the only thing marking one of these as fm's, so a
            # prefix scan is the whole identification, the same shape as BENCH_OBJECT_PREFIX.
            plan.containers += docker.container_names("fm-temp-")
        if include_images and docker is not None:
            candidates = _fm_images(docker)
            held = _images_held_by_foreign_containers(docker, candidates, set(plan.containers))
            plan.images = sorted(candidates - held.keys())
            plan.images_in_use = sorted(held.items())

    if Scope.trust in scopes:
        plan.trust = TrustStoreManager().find()

    return plan


def _fm_images(docker) -> set[str]:
    """Every image on this host that fm pulled or built, whatever pulled it first.

    Four sources, unioned then intersected with what is actually present: fm's own repositories
    at any tag, the stock set the templates name, the image each fm container actually runs, and
    anything carrying `BAKED_LABEL`.

    That last source exists because the first three can only recognise a NAME. A baked image's
    repository and tag are whatever the operator passed to `fm bake --app-image`, and once the
    bench that built it is gone it runs no container either -- so every baked image survived an
    uninstall that reported it had removed what fm built.
    """
    from frappe_manager.utils.site import get_all_docker_images

    # Both spellings: a digest-pinned image is removable as `repo@digest` and, when some other
    # pull also tagged it, as `repo:tag` -- neither alone clears both cases.
    wanted = {f"{info['name']}:{info['tag']}" for info in get_all_docker_images().values() if info["tag"]}
    wanted |= {info["image"] for info in get_all_docker_images().values()}
    wanted |= {
        image
        for name, image in docker.container_images().items()
        if name.startswith(BENCH_OBJECT_PREFIX) or name in GLOBAL_CONTAINERS
    }

    baked = set()
    for image in docker.images(label=BAKED_LABEL):
        reference = f"{image.get('Repository', '')}:{image.get('Tag', '')}"
        if image.get("Tag") and image.get("Tag") != "<none>":
            baked.add(reference)

    present = set()
    for image in docker.images():
        repository = image.get("Repository", "")
        tag = image.get("Tag", "")
        if not tag or tag == "<none>":
            continue
        reference = f"{repository}:{tag}"
        if repository.startswith(FM_IMAGE_PREFIX) or reference in wanted or reference in baked:
            present.add(reference)
    return present


def _images_held_by_foreign_containers(docker, images: set[str], removing: set[str]) -> dict[str, str]:
    """{image: container} for images some OTHER project's container runs.

    `docker rmi -f` untags an image out from under a stopped container, so a host running its own
    `redis:8-alpine` would silently lose it. Ownership is decided by whether fm is removing the
    container, not by the image's name.
    """
    held = {}
    for name, image in docker.container_images().items():
        if image in images and name not in removing:
            held.setdefault(image, name)
    return held


def _network_attached_containers(docker, network_name: str) -> list[str]:
    """Names of containers plugged into `network_name` right now, fm's or not.

    `docker network rm` fails closed on any attachment, so this is read straight from the engine
    rather than guessed from fm's own container list -- the one case that matters is exactly the
    one fm's own bookkeeping cannot see: a bench whose directory survived but whose teardown
    hasn't reached its containers yet.
    """
    containers = docker.network_inspect(network_name, format="{{json .Containers}}")
    if not isinstance(containers, dict):
        return []
    return sorted(info.get("Name", "") for info in containers.values() if info.get("Name"))


def _bench_names_from_containers(container_names: list[str]) -> list[str]:
    """`fm__<bench>__frappe` -> `<bench>`, deduplicated; a name fm did not create is kept whole."""
    names = []
    for container in container_names:
        label = container[len(BENCH_OBJECT_PREFIX) :].split("__", 1)[0] if container.startswith(BENCH_OBJECT_PREFIX) else container
        if label not in names:
            names.append(label)
    return names


def leaked_run_containers(docker, working_dirs: list[str], *, known: set[str]) -> list[str]:
    """`docker compose run --rm` containers under `working_dirs` that compose's own client-side
    cleanup never reached (the container both lives and keeps running: `--rm` for `run` is the
    CLI's job, not the daemon's, so killing the CLI leaks it -- see docker_compose.py's
    `_compose_run_timeout_cleanup`). Matched on compose's own
    `com.docker.compose.project.working_dir` label rather than the container's name: that label
    is the absolute directory fm wrote the compose file into, which nothing outside fm has any
    reason to carry, so this can never land on a container fm did not start. `known` excludes
    names already found some other way (fm's own `container_name` entries share the same label
    and project, so without this every one of them would double up here too) -- callers pass
    whatever they already matched by prefix/whitelist before calling this.
    """
    found = docker.containers_by_compose_working_dir(working_dirs)
    return sorted(name for name in found if name not in known)
