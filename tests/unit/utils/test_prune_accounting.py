"""What `fm prune` claims it reclaimed must be what it actually freed.

The `Done : ~N reclaimed` line summed only the LIVE files being rotated. Those files shrink
rather than disappear, so a run whose entire job was deleting stale archives reported
"~0 B reclaimed" while really freeing megabytes. It also used to sum sizes BEFORE deleting,
so a path `shutil.rmtree(ignore_errors=True)` silently failed to remove was still reported as
reclaimed.
"""

import shutil
from pathlib import Path

from frappe_manager.utils.prune import LogPrune, LogRotation, SessionPrune, execute_log_prune, execute_session_prune


def _archive(tmp_path, name: str, size: int):
    path = tmp_path / name
    path.write_bytes(b"x" * size)
    return path


def test_dropped_archives_count_toward_the_reclaimed_total(tmp_path):
    """The bytes a prune frees are the archives it deletes, not the live files it truncates."""
    plan = LogPrune(archives_to_drop=[_archive(tmp_path, "fm.log.1.gz", 1000)])

    assert plan.rotate_size == 0
    assert plan.drop_size == 1000


def test_archives_dropped_alongside_a_rotation_are_counted_too(tmp_path):
    """A rotation carries its own stale archives; they free disk exactly like standalone ones."""
    rotation = LogRotation(
        path=tmp_path / "fm.log",
        size=500,
        archives_to_drop=[_archive(tmp_path, "fm.log.2.gz", 300)],
    )
    plan = LogPrune(rotations=[rotation], archives_to_drop=[_archive(tmp_path, "web.log.1.gz", 200)])

    assert plan.drop_count == 2
    assert plan.drop_size == 500


def test_an_archive_already_gone_does_not_break_the_total(tmp_path):
    """The plan is built before the delete, and a concurrent logrotate may win the race."""
    plan = LogPrune(archives_to_drop=[tmp_path / "vanished.log.1.gz"])

    assert plan.drop_size == 0


def test_execute_session_prune_counts_only_sessions_that_actually_go(tmp_path, mocker):
    """A session whose rmtree is swallowed by ignore_errors must not inflate the reclaimed total."""
    good = tmp_path / "good"
    good.mkdir()
    (good / "f").write_bytes(b"x" * 100)
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "f").write_bytes(b"y" * 200)

    real_rmtree = shutil.rmtree

    def fake_rmtree(path, *args, **kwargs):
        if Path(path) == bad:
            return None  # simulates rmtree silently failing under ignore_errors=True
        return real_rmtree(path, *args, **kwargs)

    mocker.patch("frappe_manager.utils.prune.shutil.rmtree", fake_rmtree)

    plan = SessionPrune(root=tmp_path, kept=0, stale=[good, bad], size=300)
    reclaimed, failed = execute_session_prune(plan)

    assert reclaimed == 100
    assert failed == [bad]
    assert not good.exists()
    assert bad.exists()


def test_execute_log_prune_counts_only_archives_that_actually_go(tmp_path, mocker):
    """A dropped archive that fails its own unlink must not be counted as space freed."""
    good = _archive(tmp_path, "fm.log.1.gz", 500)
    bad = _archive(tmp_path, "fm.log.2.gz", 700)

    real_unlink = Path.unlink

    def fake_unlink(self, *args, **kwargs):
        if self == bad:
            raise OSError("permission denied")
        return real_unlink(self, *args, **kwargs)

    mocker.patch.object(Path, "unlink", fake_unlink)

    plan = LogPrune(archives_to_drop=[good, bad])
    reclaimed, failed = execute_log_prune(plan)

    assert reclaimed == 500
    assert failed == [bad]
    assert not good.exists()
    assert bad.exists()
