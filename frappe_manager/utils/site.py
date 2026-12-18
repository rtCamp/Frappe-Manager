import json
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

from frappe_manager import CLI_BENCHES_DIRECTORY, COMMON_SITE_CONFIG_FILE
from frappe_manager.docker import DOCKER_LINE_NOISE, DockerVolumeMount, DockerVolumeType
from frappe_manager.exceptions import InvalidBenchNameError
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.utils.registry_cache import write_registry_cache


def host_bench_dir(bench_path: Path) -> Path:
    """Host-side root of a bench's frappe-bench workspace: the bind-mount SOURCE of
    CONTAINER_BENCH_DIR. The one place the ``workspace/frappe-bench`` layout is spelled;
    versioned migrations (migration_manager/migrations/migrate_*.py) deliberately keep
    their own literal joins -- a time capsule writes the paths of its era.
    """
    return bench_path / "workspace" / "frappe-bench"


def read_bench_python_version(frappe_bench_dir: Path) -> str | None:
    """Active Python version (e.g. "3.12.9") from the uv python-default symlink, or None."""
    symlink = frappe_bench_dir / ".uv" / "python-default"
    try:
        target = Path(symlink.readlink()).name  # cpython-3.12.9-linux-x86_64-gnu
        parts = target.split("-")
        return parts[1] if len(parts) > 1 else None
    except (OSError, IndexError):
        return None


def read_bench_node_version(frappe_bench_dir: Path) -> str | None:
    """Active Node version (e.g. "v22.11.0") from the fnm default alias symlink, or None."""
    symlink = frappe_bench_dir / ".fnm" / "aliases" / "default"
    try:
        target = symlink.readlink()  # ../node-versions/v22.11.0/installation
        return next((p for p in target.parts if p.startswith("v")), None)
    except OSError:
        return None


def _git(app_path: Path, *args: str) -> str | None:
    """Run a git command in ``app_path`` (safe.directory bypasses ownership checks)."""
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "-c", "safe.directory=*", "-C", str(app_path), *args],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            return result.stdout.strip() or None
    except Exception:
        return None
    return None


def read_bench_app_refs(frappe_bench_dir: Path) -> list[dict]:
    """Per-app ``{name, ref, commit}`` from git under ``apps/`` (apps.txt order, frappe first).

    ``ref`` is the branch or tag HEAD points at (``None`` when detached on a bare commit);
    ``commit`` is the short HEAD sha. Used to stamp image labels at bake and to show
    mount-mode apps directly from disk.
    """
    apps_dir = frappe_bench_dir / "apps"
    if not apps_dir.is_dir():
        return []
    names: list[str] = []
    apps_txt = frappe_bench_dir / "sites" / "apps.txt"
    if apps_txt.exists():
        names = [n.strip() for n in apps_txt.read_text().splitlines() if n.strip()]
    for child in sorted(apps_dir.iterdir()):
        if child.name not in names and (child / ".git").exists():
            names.append(child.name)
    if "frappe" in names:
        names = ["frappe", *[n for n in names if n != "frappe"]]

    apps: list[dict] = []
    for name in names:
        app_path = apps_dir / name
        if not (app_path / ".git").exists():
            continue
        commit = _git(app_path, "rev-parse", "--short", "HEAD")
        ref = _git(app_path, "symbolic-ref", "--short", "-q", "HEAD") or _git(
            app_path, "describe", "--tags", "--exact-match"
        )
        apps.append({"name": name, "ref": ref, "commit": commit})
    return apps


def parse_docker_volume(volume_string: str, root_volumes: dict, compose_path: Path):
    string_parts = volume_string.split(":")

    if len(string_parts) > 1:
        src = string_parts[0]
        dest = string_parts[0]

        is_bind_mount = True

        if string_parts[0] in root_volumes:
            is_bind_mount = False

        if len(string_parts) > 1:
            dest = string_parts[1]

        volume_type = DockerVolumeType.bind

        if not is_bind_mount:
            volume_type = DockerVolumeType.volume

        # A third `HOST:CONTAINER:ro` segment is the only other mode `DockerVolumeMount` knows;
        # without detecting it here, reading an existing `:ro` bind back off disk and writing it
        # out again (every regeneration) silently drops the flag, since `DockerVolumeMount.__str__`
        # otherwise never emits it.
        read_only = len(string_parts) > 2 and string_parts[2] == "ro"

        docker_volume = DockerVolumeMount(src, dest, volume_type, compose_path, read_only=read_only)

        return docker_volume


def is_fqdn(hostname: str) -> bool:
    """
    https://en.m.wikipedia.org/wiki/Fully_qualified_domain_name
    """
    if not 1 < len(hostname) < 253:
        return False

    if hostname[-1] == ".":
        hostname = hostname[0:-1]

    labels = hostname.split(".")

    # DNS label: 1-63 chars, alnum at both ends, hyphens inside.
    fqdn = re.compile(r"^[a-z0-9]([a-z-0-9-]{0,61}[a-z0-9])?$", re.IGNORECASE)

    return all(fqdn.match(label) for label in labels)


def is_wildcard_fqdn(hostname: str) -> bool:
    """
    Check if the hostname is a fully qualified domain name (FQDN) with optional wildcard.

    A wildcard domain can be specified with a leading asterisk in the first label (e.g., *.example.com).
    https://en.m.wikipedia.org/wiki/Fully_qualified_domain_name
    """
    if not 1 < len(hostname) < 253:
        return False

    if hostname[-1] == ".":
        hostname = hostname[:-1]

    labels = hostname.split(".")

    fqdn_pattern = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", re.IGNORECASE)

    # Wildcard label: only legal as the FIRST label.
    wildcard_pattern = re.compile(r"^\*\.?$", re.IGNORECASE)

    status = (wildcard_pattern.match(labels[0])) and all(fqdn_pattern.match(label) for label in labels[1:])

    if status == None:
        status = False

    return status


def domain_level(domain):
    parts = domain.split(".")

    return len(parts) - 1


def validate_sitename(sitename: str | None) -> str:
    if sitename is None:
        raise ValueError("Sitename cannot be None")

    match = is_fqdn(sitename)
    typed = sitename

    if domain_level(sitename) == 0:
        sitename = sitename + ".localhost"

    if not match:
        # Quotes what was TYPED, not the `.localhost` form fm derived from it: reporting
        # 'BadName!.localhost' invents a suffix the operator never wrote. One sentence, raised
        # directly -- `output.error(..., exception=BenchException(...))` stated the same fact
        # twice in two grammars and exited 1 for what is a malformed argument.
        raise InvalidBenchNameError(
            f"'{typed}' is not a valid name: it must be a hostname -- letters, digits and "
            "hyphens, with dots separating labels.",
            suggestions=["A name without a dot gets '.localhost' appended, so 'shop' becomes 'shop.localhost'"],
        )

    return sitename


def resolve_known_name(typed: str, known: Iterable[str]) -> str | None:
    """The name in ``known`` that ``typed`` addresses, or None when it addresses none of them.

    One rule for every `BENCH/<second segment>` address fm accepts, whether that segment is a site
    or a served domain: EXACT match first, and only then the `<name>.localhost` convenience form.

    Exact first is load-bearing, not tidiness. Normalising up front made a bare-label name
    unaddressable AND silently retargeted the command at a different recorded one: on a bench
    serving both `shop` and `shop.localhost`, `fm delete shop/shop` resolved to `shop.localhost`
    and offered to drop ITS database. fm itself never creates a dotless site or alias -- `create`
    always runs `validate_sitename`, and `domain add` demands a TLD -- so a bare label only arises
    from a hand-written config or old data, which is exactly when acting on the wrong one is least
    excusable.

    Callers with no set to match against (`fm ssl --standalone` manages domains belonging to no
    bench) must not call this: there is nothing to resolve, and appending `.localhost` to someone
    else's domain would mangle it.
    """
    known = list(known)
    if typed in known:
        return typed
    if domain_level(typed) == 0 and f"{typed}.localhost" in known:
        return f"{typed}.localhost"
    return None


def get_bench_db_connection_info(site_name: str, bench_path: Path):
    """Read one SITE's database wiring from Frappe's own files.

    Keyed by SITE, which is the directory `sites/<site>/site_config.json` actually lives in. It was
    named `bench_name` while a bench held exactly one site named after it. It is not the bench name
    any more: a bench `shop` serves `shop.localhost`, so passing the bench name here finds no file,
    returns a dict with no `name` key, and every caller silently does nothing.
    """
    db_info = {}
    site_config_file = host_bench_dir(bench_path) / "sites" / site_name / "site_config.json"
    common_site_config_file = host_bench_dir(bench_path) / "sites" / COMMON_SITE_CONFIG_FILE

    db_info["password"] = None

    if common_site_config_file.exists():
        with open(common_site_config_file) as f:
            common_site_config = json.load(f)
            if common_site_config:
                db_info["host"] = common_site_config.get("db_host")
                db_info["port"] = common_site_config.get("db_port")

    if site_config_file.exists():
        with open(site_config_file) as f:
            site_config = json.load(f)
            if site_config:
                db_info["name"] = site_config["db_name"]
                db_info["user"] = site_config["db_name"]
                db_info["password"] = site_config["db_password"]
                if "db_host" in site_config:
                    db_info["host"] = site_config["db_host"]
                if "db_port" in site_config:
                    db_info["port"] = site_config["db_port"]

    return db_info


def get_all_docker_images():
    from frappe_manager.docker import ComposeFile

    temp_bench_compose_file_manager = ComposeFile(loadfile=Path("/dev/null/docker-compose.yml"))
    services_manager_compose_file_manager = ComposeFile(
        loadfile=Path("/dev/null/docker-compose.yml"),
        template_name="docker-compose.services.tmpl",
    )
    admin_tools_manager_compose_file_manager = ComposeFile(
        loadfile=Path("/dev/null/docker-compose.yml"),
        template_name="docker-compose.admin-tools.tmpl",
    )

    images = temp_bench_compose_file_manager.get_all_images()

    images.update(services_manager_compose_file_manager.get_all_images())
    images.update(admin_tools_manager_compose_file_manager.get_all_images())

    return images


def loaded_image_tag(docker, info: dict) -> str | None:
    """``info``'s paired tag, when-and-only-when it is the SAME bytes the pin names -- not
    merely a tag that resolves at all.

    `docker load` drops RepoDigests while keeping RepoTags, so a genuinely loaded image's
    paired tag carries NO RepoDigests whatsoever: that emptiness is the one signal that the
    digest half simply cannot be checked here, and is why this falls back to the tag at all.
    A tag that instead carries RepoDigests not including the wanted one is a DIFFERENT case --
    a normal pull the registry has since moved past -- and must be refused: those are provably
    OLDER bytes, not the pinned ones, and accepting them is exactly the M18 defect (a stale
    `redis:8-alpine` from a prior fmx version read as "present", so the host never pulled the
    bumped pin and `compose up --pull never` died on first container start).
    """
    tag, digest = info.get("tag"), info.get("digest")
    if not (tag and digest):
        return None
    paired = f"{info['name']}:{tag}"
    if not docker.image_exists(paired):
        return None
    local_digests = docker.image_repo_digests(paired)
    if local_digests and digest not in local_digests:
        return None
    return tag


def stock_image_present(docker, info: dict) -> bool:
    """True when ``info``'s image already has a local copy, by the daemon's own index.

    A reference that pins a digest also carries, in this repo, the tag it was pinned FROM (see
    templates/compose.images.yml). `loaded_image_tag` is the one place that tells a genuinely
    loaded image (paired tag, no RepoDigests) apart from a paired tag that is simply a stale
    pull -- only the former counts as presence here.
    """
    return docker.image_exists(info["image"]) or loaded_image_tag(docker, info) is not None


def pull_docker_images(images: list[str] | None = None) -> bool:
    """Pull every reference in ``images``, or the whole stock stack when ``images`` is omitted.

    Unconditional either way -- this is the "replace what's local with the published copy" tool
    (`fmx self update-images` calls it with no argument on purpose: that command's whole job is
    to re-point a mutable tag at the registry). A caller that wants ONLY the images genuinely
    missing filters first and passes the result in (see the first-install prefetch in
    commands/__init__.py), rather than this function silently deciding for both callers at once.
    """
    from frappe_manager.docker import DockerClient, DockerException

    docker = DockerClient()
    if images is None:
        images = [image_info["image"] for image_info in get_all_docker_images().values()]
    images_list = list(dict.fromkeys(images))

    from frappe_manager.site_manager.modules.transport import pull_failure_cause

    # Ten images, one cause. A broken credential helper or an unreachable registry fails every
    # pull for the same reason, and printing that paragraph ten times buries the one line under
    # its own repetitions. The failed images are named on the row above their shared diagnosis
    # instead, so an operator still sees which pulls did not happen.
    failures: dict[str, list[str]] = {}
    output = get_global_output_handler()

    for image in images_list:
        status = f"[fm.info]Pulling image[/fm.info] [fm.warn]{image}[/fm.warn]"
        output.change_head(status, style=None)
        try:
            pull_output = docker.pull(container_name=image, stream=True)
            output.live_lines(pull_output, padding=(0, 0, 0, 2), line_filters=DOCKER_LINE_NOISE)
        except DockerException as e:
            failures.setdefault(pull_failure_cause(image, e), []).append(image)
        else:
            output.info(f"[fm.ok]Pulled[/fm.ok] [fm.info]{image}[/fm.info]")

    for cause, images_failed in failures.items():
        # display_error, not error(): error() always re-raises, which aborted the loop on the
        # first failure and made `return False` (and its callers' cleanup) unreachable.
        output.display_error(f"[fm.error]Could not pull[/fm.error] {', '.join(images_failed)}")
        output.display_error(cause)

    return not failures


def missing_stock_images() -> list[str]:
    """References in the stock stack with no local copy, by `stock_image_present` -- the ones a
    pull actually needs to fetch. De-duplicated, no registry contact.
    """
    from frappe_manager.docker import DockerClient

    docker = DockerClient()
    seen: set[str] = set()
    missing: list[str] = []
    for info in get_all_docker_images().values():
        reference = info["image"]
        if reference in seen:
            continue
        seen.add(reference)
        if not stock_image_present(docker, info):
            missing.append(reference)
    return missing


def stock_images_missing() -> bool:
    """True when any image the stock stack needs is absent from this daemon, per
    `missing_stock_images`.
    """
    return bool(missing_stock_images())


def check_docker_images() -> dict[str, tuple[str, str]]:
    """``{reference: (kind, digest)}`` for every stock image whose local copy is not the one this
    fm asks for -- the "behind" half of ``describe_docker_images``, kept for the callers that act
    only on a problem."""
    return {ref: (kind, digest) for ref, kind, digest, _ in describe_docker_images() if kind not in ("ok", "unreachable")}


def describe_docker_images() -> list[tuple[str, str, str, str]]:
    """``(reference, kind, digest, detail)`` for every stock image, the matching ones included.

    ``kind`` is ``ok``, ``pinned`` (the reference names a digest and no local copy can be found
    for it, by digest or by its paired tag), ``moved`` (a floating tag now points somewhere else
    in the registry), or ``unreachable`` (the registry gave no answer -- reported, never counted
    as behind, since a report that cannot be made is not a problem with the host).

    A pinned image is NEVER compared against its tag in the registry: the tag keeps moving and
    the pin does not, so that comparison would report every host behind forever and the warning
    would stop meaning anything. Only a newer fm changes a pin.

    Local digest, not image id: an id is per-daemon and never equals a registry digest.

    One registry call per DISTINCT reference, and all of them at once: the bench, workers and
    admin-tools composes each name fm's own frappe image, so a per-entry loop asked the registry
    about it three times, at seconds per call -- measured at 33s on a host that was entirely up
    to date.

    Every answered reference is written into the registry cache (`frappe_manager.utils.
    registry_cache`) as it is learned, so `fmx self update-images --check` keeps `fmx info`'s
    cache warm for free -- the one place `fmx info` otherwise has no way to learn a stock image
    moved without a live lookup of its own.
    """
    from concurrent.futures import ThreadPoolExecutor

    from frappe_manager.docker import DockerClient

    docker = DockerClient()
    unique: dict[str, dict] = {}
    for info in sorted(get_all_docker_images().values(), key=lambda i: i["image"]):
        unique.setdefault(info["image"], info)

    rows: list[tuple[str, str, str, str]] = []
    floating: dict[str, dict] = {}
    for reference, info in unique.items():
        if not info["digest"]:
            floating[reference] = info
            continue
        # `docker load` drops RepoDigests but keeps RepoTags, so a loaded image fails a straight
        # digest lookup even though the exact bytes are present -- `stock_image_present` accepts
        # the paired tag as the same evidence a normal pull would have left, so this agrees with
        # the prefetch/migration pull-skip instead of telling an operator to pull something those
        # already treat as present.
        if stock_image_present(docker, info):
            rows.append((reference, "ok", info["digest"], "pinned, on disk"))
        else:
            rows.append((reference, "pinned", info["digest"], "pin not on disk"))

    if floating:
        with ThreadPoolExecutor(max_workers=len(floating)) as pool:
            published = dict(zip(floating, pool.map(docker.registry_digest, floating)))
        for reference in floating:
            registry = published[reference]
            if not registry:
                rows.append((reference, "unreachable", "", "registry did not answer"))
                continue
            write_registry_cache(reference, registry)
            local = docker.image_repo_digests(reference)
            if not local and not docker.image_exists(reference):
                # An absent image also answers `[]` here, and it used to land in "ok": `--check`
                # called an image current that was not on the host at all, and the next command
                # that needed it went to the registry. The digest branch above never had this
                # hole, so the two halves of this report disagreed with each other.
                rows.append((reference, "absent", registry, "not on disk"))
            elif local and registry not in local:
                rows.append((reference, "moved", registry, "newer build published"))
            else:
                rows.append((reference, "ok", registry, "matches the registry"))

    return sorted(rows, key=lambda row: row[0])


def get_sitename_from_current_path() -> str | None:
    current_path = Path().absolute()
    sites_path = CLI_BENCHES_DIRECTORY.absolute()

    if not current_path.is_relative_to(sites_path):
        return None

    sitename_list = list(current_path.relative_to(sites_path).parts)

    if not sitename_list:
        return None

    sitename = sitename_list[0]
    if is_fqdn(sitename):
        return sitename


def is_default_worker(worker_name: str) -> bool:
    default_workers = ["long-worker", "short-worker"]

    for dw in default_workers:
        if dw == worker_name:
            return True

    return False
