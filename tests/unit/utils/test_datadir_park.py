"""The park marker is the guard between an ordinary `fmx start` and a fresh database created
over a datadir moved aside mid-rollback. An ABSENT marker fails OPEN (`read_marker` returns
`None`, `_refuse_if_datadir_parked` waves the start through), which is exactly the gap a crash
between `write_text` and the bytes reaching disk, or ENOSPC, used to produce silently. `write_marker`
now goes through `write_text_atomic` and reads its own write back before returning, so that gap
surfaces as a raised exception BEFORE the caller moves any data, instead of a silent miss later.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from frappe_manager.utils.datadir_park import ParkedDatadirMarker, marker_path, read_marker, write_marker


def test_write_marker_is_atomic_and_leaves_no_temp_file(tmp_path):
    write_marker(tmp_path, engine="mariadb", parked_to=tmp_path / "parked")

    assert read_marker(tmp_path) == ParkedDatadirMarker(engine="mariadb", parked_to=str(tmp_path / "parked"))
    assert list(tmp_path.iterdir()) == [marker_path(tmp_path)]


def test_a_write_failing_midway_leaves_no_marker_and_raises(tmp_path):
    """Full disk surfaces at `os.fsync`, after the temp file already has bytes in it -- the same
    failure mode `write_text_atomic` protects every other on-disk writer from."""
    with (
        patch("frappe_manager.utils.atomic_write.os.fsync", side_effect=OSError(28, "No space left on device")),
        pytest.raises(OSError),
    ):
        write_marker(tmp_path, engine="mariadb", parked_to=tmp_path / "parked")

    assert read_marker(tmp_path) is None
    assert list(tmp_path.iterdir()) == []


def test_a_marker_that_fails_to_read_back_refuses_instead_of_returning(tmp_path):
    """Simulates the write landing but the read-back disagreeing with it (e.g. something else
    raced the write). The caller (a migration rollback step) calls `write_marker` BEFORE moving
    any data, so this exception is what stops the move from happening over an unguarded gap."""
    with (
        patch("frappe_manager.utils.datadir_park.read_marker", return_value=None),
        pytest.raises(OSError, match="did not read back"),
    ):
        write_marker(tmp_path, engine="mariadb", parked_to=tmp_path / "parked")


def test_a_corrupt_marker_still_reads_as_parked_not_absent(tmp_path):
    """Unchanged behaviour this fix must not regress: a marker present but unparseable is a
    reader-side signal, not a writer-side one, and must keep failing closed."""
    marker_path(tmp_path).write_text("not json {{{")

    marker = read_marker(tmp_path)

    assert marker is not None
    assert marker.parked_to == "(marker unreadable)"
