"""`write_text_atomic` is the one place fm writes a file something else reads back as
authoritative (`common_site_config.json`, `site_config.json`, `bench_config.toml`,
`docker-compose.yml`, `apps.txt`). The real risk is the write reaching disk, so failure is
simulated at `os.fsync` -- the call that actually talks to the device -- never by mocking
`write_text_atomic` itself.
"""

from unittest.mock import patch

import pytest

from frappe_manager.utils.atomic_write import write_text_atomic


def test_success_replaces_the_target_and_leaves_no_temp_file(tmp_path):
    path = tmp_path / "common_site_config.json"
    path.write_text('{"a": 1}')

    write_text_atomic(path, '{"a": 2}')

    assert path.read_text() == '{"a": 2}'
    assert list(tmp_path.iterdir()) == [path]


def test_a_write_failing_midway_leaves_the_original_file_intact(tmp_path):
    """A full disk surfaces at `os.fsync`, after the temp file already has bytes in it -- the
    scenario that truncated `common_site_config.json` for every container in a bench."""
    path = tmp_path / "common_site_config.json"
    path.write_text('{"maintenance_mode": 0}')

    with (
        patch("frappe_manager.utils.atomic_write.os.fsync", side_effect=OSError(28, "No space left on device")),
        pytest.raises(OSError),
    ):
        write_text_atomic(path, '{"maintenance_mode": 1}')

    assert path.read_text() == '{"maintenance_mode": 0}'  # original survives, not truncated
    assert list(tmp_path.iterdir()) == [path]  # temp file cleaned up, nothing left behind


def test_a_write_failing_midway_leaves_no_file_when_the_target_was_new(tmp_path):
    path = tmp_path / "new_site_config.json"

    with (
        patch("frappe_manager.utils.atomic_write.os.fsync", side_effect=OSError(28, "No space left on device")),
        pytest.raises(OSError),
    ):
        write_text_atomic(path, "{}")

    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_a_brand_new_file_gets_written(tmp_path):
    path = tmp_path / "new.json"

    write_text_atomic(path, "{}")

    assert path.read_text() == "{}"


def test_mode_defaults_to_matching_the_existing_target(tmp_path):
    """Routing a write through here must not silently tighten or loosen permissions a running
    container already relies on."""
    path = tmp_path / "site_config.json"
    path.write_text("{}")
    path.chmod(0o640)

    write_text_atomic(path, "{}")

    assert (path.stat().st_mode & 0o777) == 0o640


def test_explicit_mode_overrides_the_existing_target(tmp_path):
    path = tmp_path / "bench_config.toml"
    path.write_text("x = 1")
    path.chmod(0o644)

    write_text_atomic(path, "x = 2", mode=0o600)

    assert (path.stat().st_mode & 0o777) == 0o600
