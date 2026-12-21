"""CLI_BENCHES_DIRECTORY (frappe_manager/__init__.py): resolved ONCE at import time from
whichever of `benches`/`sites` exists under CLI_DIR, so the module must be re-imported fresh
against each disk shape -- patching the constant after the fact would just prove the patch.
"""

import importlib
import sys

import pytest


@pytest.fixture
def reload_home(monkeypatch):
    """Re-imports `frappe_manager` against a fake home, then restores the ORIGINAL module
    object into sys.modules: left pointed at an env-pinned reload, every later test importing
    `frappe_manager` would silently inherit this test's fake CLI_DIR."""
    original = sys.modules["frappe_manager"]

    def _reload(home):
        monkeypatch.setenv("FMX_HOME", str(home))
        monkeypatch.delenv("FRAPPE_MANAGER_HOME", raising=False)
        sys.modules.pop("frappe_manager", None)
        return importlib.import_module("frappe_manager")

    yield _reload
    sys.modules["frappe_manager"] = original


def test_new_folder_wins_when_both_exist(tmp_path, reload_home):
    (tmp_path / "benches").mkdir()
    (tmp_path / "sites").mkdir()

    mod = reload_home(tmp_path)

    assert mod.CLI_BENCHES_DIRECTORY == tmp_path / "benches"


def test_legacy_folder_used_when_only_it_exists(tmp_path, reload_home):
    (tmp_path / "sites").mkdir()

    mod = reload_home(tmp_path)

    assert mod.CLI_BENCHES_DIRECTORY == tmp_path / "sites"


def test_new_folder_chosen_on_a_fresh_home_where_neither_exists(tmp_path, reload_home):
    mod = reload_home(tmp_path)

    assert mod.CLI_BENCHES_DIRECTORY == tmp_path / "benches"
