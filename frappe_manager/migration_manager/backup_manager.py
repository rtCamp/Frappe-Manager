import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from frappe_manager import CLI_BENCHES_DIRECTORY, CLI_DIR
from frappe_manager.logger import get_logger
from frappe_manager.migration_manager.migration_constants import TIMESTAMP_COLLISION_RETRY_DELAY_SECONDS
from frappe_manager.migration_manager.restore_manifest import RestoreManifest


@dataclass
class BackupData:
    src: Path
    dest: Path
    bench: str | None = None
    bench_path: Path | None = None
    prefix_timestamp: bool = False
    allow_restore: bool = True
    # Set only by park_directory(): the live path was MOVED into the backup, not copied, so
    # restore() must move it back, not copy -- a copy would leave the parked directory behind
    # at real_dest forever, and for a multi-GB datadir a copy is also the slow rollback this
    # path exists to avoid.
    restore_by_move: bool = False
    _is_restored: bool = False

    _used_timestamps: ClassVar[set[str]] = set()

    @property
    def is_restored(self) -> bool:
        return self._is_restored

    @is_restored.setter
    def is_restored(self, v: bool) -> None:
        self._is_restored = v

    def __post_init__(self):
        file_name = self.dest.name

        if self.prefix_timestamp:
            file_name = self._generate_unique_timestamp_filename()

        self.real_dest = self.dest.parent
        self.real_dest: Path = self.real_dest / file_name

    def _generate_unique_timestamp_filename(self) -> str:
        base_name = self.dest.name
        timestamp = datetime.now().strftime("%d-%b-%y--%H-%M-%S")

        while timestamp in BackupData._used_timestamps:
            time.sleep(TIMESTAMP_COLLISION_RETRY_DELAY_SECONDS)
            timestamp = datetime.now().strftime("%d-%b-%y--%H-%M-%S-%f")[:23]

        BackupData._used_timestamps.add(timestamp)
        return f"{base_name}-{timestamp}"

    def exists(self):
        return self.dest.exists()


CLI_MIGARATIONS_DIR = CLI_DIR / "backups"

# No retention machinery lives here: cleanup is command-triggered only (`fm prune`,
# `fm services prune`; engine in utils/prune.py). Migrations print a size-aware hint
# after success -- they never delete history, because backups ARE the rollback.


class BackupManager:
    _active_sessions: ClassVar[set[str]] = set()

    def __init__(
        self,
        name: str,
        backup_group_name: str = "migrations",
        benches_dir: Path = CLI_BENCHES_DIRECTORY,
        # None -> CLI_MIGARATIONS_DIR resolved at CALL time (module global), never a
        # def-time default: the test suite repoints the module attribute to keep managers
        # and pruning away from the real ~/frappe/backups, and a def-time binding is deaf
        # to that.
        backup_dir: Path | None = None,
        skip_file_backups: bool = False,
    ):
        # The kind-scoped backup policy is enforced HERE, the one chokepoint every file backup
        # flows through, so no migration needs to know it exists. Database dumps don't pass
        # through this class; their chokepoint is MigrationBase.bench_db_backup.
        self.skip_file_backups = skip_file_backups
        self.name = name
        self.backup_group_name = backup_group_name
        self.migration_timestamp = self._generate_unique_session_timestamp()
        self.root_backup_dir: Path = (backup_dir or CLI_MIGARATIONS_DIR) / backup_group_name / self.migration_timestamp
        self.benches_dir: Path = benches_dir
        self.backup_dir: Path = self.root_backup_dir / self.name
        self.bench_backup_dir: Path = Path("backups") / backup_group_name / self.migration_timestamp
        self.backups = []
        self.new_files = []
        self.logger = get_logger(component="migration")
        # One RestoreManifest per directory a backup actually lands in (the global session
        # dir, and one per bench whose files this session has touched) -- created lazily
        # alongside the directory itself, same reasoning as the session dir below.
        self._manifests: dict[Path, RestoreManifest] = {}
        # Session directory is created LAZILY, by the first actual backup (backup() mkdirs its
        # dest parent): constructing a manager is not a promise anything gets backed up, and an
        # eager mkdir here would litter real installs with thousands of empty timestamp dirs.

    def manifest_for(self, directory: Path) -> RestoreManifest:
        manifest = self._manifests.get(directory)
        if manifest is None:
            manifest = self._manifests[directory] = RestoreManifest(directory)
        return manifest

    @property
    def restore_manifest(self) -> RestoreManifest:
        """The manifest for this manager's own session dir -- what a migration's datadir/
        volume/dump calls (outside `backup()`/`park_directory()`) record into directly."""
        return self.manifest_for(self.backup_dir)

    def _generate_unique_session_timestamp(self) -> str:
        timestamp = datetime.now().strftime("%d-%b-%y--%H-%M-%S")

        while timestamp in BackupManager._active_sessions:
            time.sleep(TIMESTAMP_COLLISION_RETRY_DELAY_SECONDS)
            timestamp = datetime.now().strftime("%d-%b-%y--%H-%M-%S-%f")[:23]

        BackupManager._active_sessions.add(timestamp)
        return timestamp

    def backup(
        self,
        src: Path,
        dest: Path | None = None,
        bench_name: str | None = None,
        allow_restore: bool = True,
    ):
        if self.skip_file_backups:
            self.logger.debug(f"Backup skipped by policy (--skip-backup/--skip-config-backup): {src}")
            return None
        if not src.exists():
            return None

        backup_dest = dest
        if not backup_dest:
            backup_dest = self.backup_dir / src.name

            if bench_name:
                backup_dest = self.benches_dir / bench_name / self.bench_backup_dir / self.name / src.name

                if self.name == self.backup_group_name:
                    backup_dest = self.benches_dir / bench_name / self.bench_backup_dir / src.name

        # First write wins. A migration touches the same file from several steps, and every later
        # `backup()` of it would otherwise copy the ALREADY-MUTATED version over the pristine one
        # at the same destination -- so a rollback would restore a half-migrated compose or
        # bench_config rather than what the operator started with.
        existing = next((b for b in self.backups if b.src == src and b.dest == backup_dest), None)
        if existing is not None:
            self.logger.debug(f"Backup already taken this session, keeping the first: {src}")
            return existing

        backup_data = BackupData(src, backup_dest, bench=bench_name, allow_restore=allow_restore)

        if not backup_data.real_dest.parent.exists():
            backup_data.real_dest.parent.mkdir(parents=True, exist_ok=True)

        self.logger.debug(f"Backup: {backup_data.src} => {backup_data.real_dest} ")

        if src.is_dir():
            shutil.copytree(backup_data.src, backup_data.real_dest)
        else:
            shutil.copy2(backup_data.src, backup_data.real_dest)

        self.backups.append(backup_data)
        self._record_file_backup(backup_data)

        return backup_data

    def park_directory(self, src: Path, dest: Path, allow_restore: bool = True, what: str | None = None):
        """
        Move (not copy) a directory into this backup session: for a datadir-sized tree,
        copying it just to have a pristine original is the slow half of the upgrade, and the
        live path is about to be upgraded in place anyway, so moving the original out of the
        way and upgrading what is left at `src` is both the backup and the room for the
        upgrade to run in. Restored by moving it straight back (see `restore_by_move` on
        `BackupData`), which is what makes that rollback instant.

        `what` overrides the restore-manifest entry's description for callers that know more
        than "a directory was parked" (the rollback ladder's own parked-upgraded and
        parked-mismatch dirs); left at the generic default otherwise.
        """
        if not src.exists():
            return None

        # First write wins, same reasoning as `backup()`: a retried step must not park an
        # already-upgraded directory over the one pristine copy this session took.
        existing = next((b for b in self.backups if b.src == src and b.dest == dest), None)
        if existing is not None:
            self.logger.debug(f"Already parked this session, keeping the first: {src}")
            return existing

        backup_data = BackupData(src, dest, allow_restore=allow_restore, restore_by_move=True)

        if not backup_data.real_dest.parent.exists():
            backup_data.real_dest.parent.mkdir(parents=True, exist_ok=True)

        self.logger.debug(f"Park: {backup_data.src} => {backup_data.real_dest} ")

        # shutil.move renames when src/dest share a filesystem and falls back to a copy +
        # rmtree only when they do not -- exactly the two cases this method promises.
        shutil.move(str(backup_data.src), str(backup_data.real_dest))

        self.backups.append(backup_data)
        self._record_parked_directory(backup_data, what)

        return backup_data

    def _record_file_backup(self, backup_data: "BackupData") -> None:
        kind = "directory" if backup_data.src.is_dir() else "file"
        self.manifest_for(backup_data.real_dest.parent).record(
            name=backup_data.real_dest.name,
            what=f"Pre-migration copy of {backup_data.src.name} ({kind}), taken before this migration changed it.",
            location=backup_data.real_dest,
            restore=(
                f"Stop anything currently reading {backup_data.src}, if it is running.",
                f"Copy {backup_data.real_dest} back to {backup_data.src}, replacing what is there now.",
            ),
            verify=(f"{backup_data.src} matches this backup, and whatever reads it starts normally.",),
        )

    def _record_parked_directory(self, backup_data: "BackupData", what: str | None) -> None:
        self.manifest_for(backup_data.real_dest.parent).record(
            name=backup_data.real_dest.name,
            what=what
            or f"Directory moved aside during rollback; holds what was at {backup_data.src} the moment it was parked here.",
            location=backup_data.real_dest,
            restore=(
                f"Stop whatever uses {backup_data.src}.",
                f"Remove or rename whatever now occupies {backup_data.src}.",
                f"Move it back: mv {backup_data.real_dest} {backup_data.src}",
            ),
            verify=(f"{backup_data.src} holds what you expect, and the service that owns it starts normally.",),
        )

    def restore(self, backup_data, force=False):
        """
        Restore a backup. `backup()` takes a directory backup with copytree, so restoring it
        must come back the same way `shutil.copy` cannot: a bare `copy` raised on every
        directory restore until this handled both shapes.
        """
        if not backup_data.allow_restore:
            return None

        if not backup_data.real_dest.exists():
            # Returning None here is indistinguishable from a restore that worked, and the caller
            # then prints "rollback successful" over the gap. A backup that is not where it was
            # recorded is the one thing a rollback cannot recover from quietly.
            from frappe_manager.output_manager import get_global_output_handler

            get_global_output_handler().warning(
                f"Rollback could not restore {backup_data.src}: its backup is missing from "
                f"{backup_data.real_dest}. That file is unchanged from before the rollback."
            )
            return None

        if force:
            self.logger.debug(f"Restore: {backup_data.real_dest} => {backup_data.src} ")
            if backup_data.src.exists():
                if backup_data.src.is_dir():
                    shutil.rmtree(backup_data.src)
                else:
                    backup_data.src.unlink()

        if backup_data.restore_by_move:
            # A park moved the directory OUT; restoring moves it back IN, a rename whenever
            # possible -- the only way a multi-GB datadir rollback is instant rather than a
            # second multi-GB copy.
            dest = shutil.move(str(backup_data.real_dest), str(backup_data.src))
            # The parked copy no longer exists at real_dest after the move: an entry still
            # naming it would claim a restored artifact is present when it is not.
            self.manifest_for(backup_data.real_dest.parent).forget(backup_data.real_dest.name)
        elif backup_data.real_dest.is_dir():
            dest = shutil.copytree(backup_data.real_dest, backup_data.src, dirs_exist_ok=True)
        else:
            dest = shutil.copy(backup_data.real_dest, backup_data.src)

        backup_data.is_restored = True

        return dest

    def delete(self, backup_data):
        """
        Delete a specific backup.
        """
        if not backup_data.real_dest.exists():
            return

        shutil.rmtree(backup_data.real_dest)

        self.backups.remove(backup_data)
        self.manifest_for(backup_data.real_dest.parent).forget(backup_data.real_dest.name)

    def track_new_file(self, filepath: Path):
        """
        Track a newly created file so it can be cleaned up during rollback.

        Args:
            filepath: Path to the newly created file.
        """
        if filepath.exists():
            self.new_files.append(filepath)
            self.logger.debug(f"Tracked new file for rollback cleanup: {filepath}")

    def cleanup_new_files(self):
        """
        Delete all tracked newly created files (used during rollback).
        """
        for filepath in self.new_files:
            if filepath.exists():
                if filepath.is_dir():
                    shutil.rmtree(filepath)
                else:
                    filepath.unlink()
                self.logger.debug(f"Cleaned up new file: {filepath}")

        self.new_files.clear()
