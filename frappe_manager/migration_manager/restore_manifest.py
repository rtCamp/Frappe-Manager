"""
Writes the restore procedure for a backup session next to the artifacts it describes,
not only to terminal output an operator may have scrolled past.

Plain text, not JSON/YAML like pre-upgrade-db-state-*.json or the park marker: those are
read back by fm's OWN code, which can afford a parser. RESTORE.txt is read by a person
during an outage with no fm command running to parse it for them -- `cat`, `less`, or any
editor has to be enough, so nothing here may need a tool fm itself needed to be broken to
require.
"""

from __future__ import annotations

import tarfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from frappe_manager import CLI_SERVICES_DIRECTORY

RESTORE_FILENAME = "RESTORE.txt"

_HEADER = (
    "Restore procedure for this backup session.\n"
    "Regenerated whenever an artifact here changes; hand edits do not survive the next one.\n"
    "Only artifacts that exist in this directory right now are listed below -- an artifact\n"
    "removed or replaced since this was last written has no entry here either.\n"
)

# The compose service name an operator has to stop/start is ambiguous mid-rollback (this
# migration renames global-db -> mariadb), and restore text written at backup time cannot
# know which side of that rename a later restore runs on.
_DB_SERVICE_HINT = "the shared database service (named global-db before this migration's rename, mariadb after)"
_COMPOSE_PATH = CLI_SERVICES_DIRECTORY / "docker-compose.yml"


@dataclass
class RestoreArtifact:
    name: str
    what: str
    location: str
    restore: tuple[str, ...]
    verify: tuple[str, ...]
    # None for artifacts with no single engine version (a config file, a parked directory
    # whose contents a generic mover never inspects) -- never guessed in that case.
    engine_image: str | None = None
    written_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    def render(self) -> str:
        lines = [
            "=" * 78,
            self.name,
            "=" * 78,
            f"What:    {self.what}",
            f"Where:   {self.location}",
            f"Written: {self.written_at}",
        ]
        if self.engine_image:
            # The version that WROTE this data, not whatever the host happens to run by the
            # time it is read -- the one fact a restore a month later cannot re-derive from
            # the artifact itself.
            lines.append(f"Engine:  {self.engine_image}")
        lines.append("Restore:")
        lines.extend(f"  {i}. {step}" for i, step in enumerate(self.restore, 1))
        lines.append("Verify:")
        lines.extend(f"  - {step}" for step in self.verify)
        return "\n".join(lines) + "\n"


class RestoreManifest:
    """Bound to one session directory; every artifact BackupManager or a migration records
    into it lands in the SAME RESTORE.txt, so a session holding a datadir, a dump, and
    config files reads as one file naming all three, not one file each an operator has to
    go hunting for.
    """

    def __init__(self, session_dir: Path):
        self.session_dir = session_dir
        self._entries: dict[str, RestoreArtifact] = {}

    def record(
        self,
        *,
        name: str,
        what: str,
        location: Path | str,
        restore: Iterable[str],
        verify: Iterable[str],
        engine_image: str | None = None,
    ) -> None:
        self._entries[name] = RestoreArtifact(
            name=name,
            what=what,
            location=str(location),
            restore=tuple(restore),
            verify=tuple(verify),
            engine_image=engine_image,
        )
        self._write()

    def forget(self, name: str) -> None:
        if name not in self._entries:
            return
        del self._entries[name]
        self._write()

    def names(self) -> frozenset[str]:
        return frozenset(self._entries)

    def _write(self) -> None:
        path = self.session_dir / RESTORE_FILENAME
        if not self._entries:
            # The last artifact in a session was just forgotten (compression replaces one
            # entry with another, never leaving zero, but a generic caller could): a file
            # naming nothing actually here is worse than no file.
            path.unlink(missing_ok=True)
            return
        self.session_dir.mkdir(parents=True, exist_ok=True)
        body = _HEADER + "\n" + "\n".join(entry.render() for entry in self._entries.values())
        path.write_text(body)


def _tar_top_level_name(archive_path: Path) -> str:
    """The real first path component inside `archive_path`, read from the archive itself
    rather than assumed. The migration-time datadir archive wraps its contents in the live
    datadir's own name (`tar -czf ... -C datadir.parent datadir.name`); the archive
    `on_migration_success` writes afterward wraps the SAME bytes in the session backup's own
    name instead (`tarfile.add(src, arcname=src.name)`, `src.name == "mariadb-datadir"`) --
    two different shapes an instruction composed from intent, not content, drifted out of
    sync with once, landing a restored datadir one directory too deep.

    "" on any read failure (a mid-write or corrupt archive): never worth failing a BACKUP
    over text a restore may never need, but never worth asserting a name then either.
    """
    try:
        with tarfile.open(archive_path, "r:gz") as tar:
            first = tar.next()
    except (OSError, tarfile.TarError):
        return ""
    if first is None:
        return ""
    name = first.name[2:] if first.name.startswith("./") else first.name
    return name.split("/", 1)[0]


def record_datadir_backup(manifest: RestoreManifest, backup: dict, datadir: Path, engine_image: str) -> None:
    """`backup` is the dict `_copy_datadir_with_disk_gate` returns: `{"tier": "copy"|"archive",
    "path": ...}`. Same shape wins both tiers, so one function renders either.
    """
    path = Path(backup["path"])
    compose_restart = (
        f"Make sure {_COMPOSE_PATH} has the image set to {engine_image} for global-db/mariadb, "
        f"then start it: docker compose -f {_COMPOSE_PATH} up -d <service>"
    )
    if backup["tier"] == "copy":
        what = "Pre-upgrade copy of the MariaDB datadir (uncompressed), taken cold while the engine was stopped."
        extract = f"Copy it into place: cp -a {path}/. {datadir}"
    else:
        what = (
            "Pre-upgrade copy of the MariaDB datadir, compressed (archive tier: too little free "
            "disk for an uncompressed copy at backup time)."
        )
        top = _tar_top_level_name(path)
        if top and top != datadir.name:
            # This archive's own top-level entry is not the live datadir's name (the
            # post-success recompression names it after the SESSION backup instead) --
            # extract next to it, then rename that entry, so either archive shape lands
            # at the same `datadir`.
            extract = f"Extract it: tar -xzf {path} -C {datadir.parent} && mv {datadir.parent / top} {datadir}"
        else:
            extract = f"Extract it into place: tar -xzf {path} -C {datadir.parent}"

    manifest.record(
        name=path.name,
        what=what,
        location=path,
        restore=(
            f"Stop {_DB_SERVICE_HINT}: docker compose -f {_COMPOSE_PATH} stop <service>",
            f"Remove or move aside whatever is currently at {datadir}.",
            extract,
            compose_restart,
        ),
        verify=(
            "The engine starts and accepts connections (docker compose logs shows no crash loop).",
            "SHOW DATABASES; lists the same databases as the pre-upgrade-db-state-*.json record "
            "in this same directory, if one exists.",
        ),
        engine_image=engine_image,
    )


def record_volume_backup(manifest: RestoreManifest, backup: dict, volume: str, engine_image: str) -> None:
    """`backup` is the dict `_copy_volume_with_disk_gate` returns: `{"tier": "copy", "volume":
    ...}` or `{"tier": "archive", "path": ...}`.
    """
    clear_live = (
        f'Clear the live volume: docker run --rm -v {volume}:/data alpine:3 sh -c '
        f'"rm -rf /data/..?* /data/.[!.]* /data/* 2>/dev/null; true"'
    )
    compose_restart = (
        f"Make sure {_COMPOSE_PATH} has the image set to {engine_image} for global-db/mariadb, "
        f"then start it: docker compose -f {_COMPOSE_PATH} up -d <service>"
    )
    if backup["tier"] == "copy":
        name = backup["volume"]
        what = (
            "Pre-upgrade copy of the MariaDB named-volume data, kept as its own docker volume "
            "(not a file in this directory) -- the fast-restore tier."
        )
        location = f"docker volume: {name}"
        bring_back = (
            f"Copy the backup volume back in: docker run --rm -v {name}:/from:ro -v {volume}:/to "
            f'alpine:3 sh -c "cp -a /from/. /to/"'
        )
    else:
        path = Path(backup["path"])
        name = path.name
        what = "Pre-upgrade copy of the MariaDB named-volume data, compressed into this archive (archive tier)."
        location = path
        bring_back = (
            f"Extract the archive into it: docker run --rm -v {volume}:/data -v {path.parent}:/backup:ro "
            f'alpine:3 sh -c "tar -xzf /backup/{path.name} -C /data"'
        )

    manifest.record(
        name=name,
        what=what,
        location=location,
        restore=(
            f"Stop {_DB_SERVICE_HINT}: docker compose -f {_COMPOSE_PATH} stop <service>",
            clear_live,
            bring_back,
            compose_restart,
        ),
        verify=(
            "The engine starts and accepts connections (docker compose logs shows no crash loop).",
            "SHOW DATABASES; lists the same databases as the pre-upgrade-db-state-*.json record "
            "in this same directory, if one exists.",
        ),
        engine_image=engine_image,
    )


def record_dump_backup(
    manifest: RestoreManifest, dump_path: Path, engine_image: str, *, sample_site: tuple[str, str] | None = None
) -> None:
    """`sample_site`, when known, is `(site_name, db_user)` for one real site on this host: a
    root connect and `SHOW DATABASES` both pass on a restored server whose site grants never
    got flushed back into memory (MariaDB only reads grant tables at startup or on an explicit
    FLUSH PRIVILEGES), so neither verify step below can tell that state apart from a genuinely
    working one. A login as an actual site is the one check that can.
    """
    verify = [
        "The engine starts and accepts connections.",
        "SHOW DATABASES; lists the databases you expect to have had before the upgrade.",
    ]
    if sample_site is not None:
        site, db_user = sample_site
        verify.append(
            f"As a site, not just root -- the two checks above pass even when a site's own login is broken: "
            f"docker exec -it <container for the db service> mariadb -u'{db_user}' -p {db_user} -e 'SELECT 1' "
            f"(enter the password already set for {site} in its site_config.json when prompted -- it is not "
            "repeated here)."
        )
    manifest.record(
        name=dump_path.name,
        what=(
            f"Pre-upgrade logical dump of every database on the shared engine, taken while "
            f"{engine_image} was still running -- the deepest rollback rung, for when the "
            "datadir/volume backup above does not verify."
        ),
        location=dump_path,
        restore=(
            f"Start a fresh {engine_image} against an EMPTY datadir/volume.",
            f"Load it with the client already configured for this engine: zcat {dump_path} | "
            "docker exec -i <container for the db service> mariadb -uroot -p (enter the root "
            "password already set for this install when prompted -- it is not repeated here).",
        ),
        verify=tuple(verify),
        engine_image=engine_image,
    )


def replace_with_compressed_datadir_backup(
    manifest: RestoreManifest, old_path: Path, archive_path: Path, datadir: Path, engine_image: str
) -> None:
    """Called once `on_migration_success` has turned the copy-tier directory into a tar.gz
    and removed the directory: the old entry describes bytes that no longer exist, and the
    new archive is what a restore now has to read instead.
    """
    manifest.forget(old_path.name)
    record_datadir_backup(manifest, {"tier": "archive", "path": archive_path}, datadir, engine_image)


def replace_with_compressed_volume_backup(
    manifest: RestoreManifest, old_volume: str, archive_path: Path, volume: str, engine_image: str
) -> None:
    manifest.forget(old_volume)
    record_volume_backup(manifest, {"tier": "archive", "path": archive_path}, volume, engine_image)
