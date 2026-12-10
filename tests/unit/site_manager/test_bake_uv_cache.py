"""Contract tests for B124: `.uv/cache` must never ride into a baked image.

`UV_CACHE_DIR` (bench_app.py) points every bench's uv straight at
`<frappe-bench>/.uv/cache`, so a provisioned bench's wheel downloads -- hundreds
of MB on a real app -- land in the exact directory `fm bake` stages into the
runtime image. `_clear_uv_cache` is the single place that empties it back out
while leaving the directory present and writable (runtime needs it to exist
unconditionally). `_copy_workspace`'s own handling of the same contract is
covered in test_bake_workspace_source.py.
"""

import stat
from unittest.mock import MagicMock

import pytest

from frappe_manager.site_manager.bench_config import AppConfig, BenchConfig, FMBenchEnvType
from frappe_manager.site_manager.modules import bake as bake_module
from frappe_manager.site_manager.modules.bake import BakeManager, _clear_uv_cache


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_clear_uv_cache_empties_contents_but_keeps_dir_writable(tmp_path):
    cache = tmp_path / ".uv" / "cache"
    cache.mkdir(parents=True)
    (cache / "wheel-abc123.whl").write_bytes(b"0" * 1024)
    (cache / "nested").mkdir()
    (cache / "nested" / "x").write_text("y")

    _clear_uv_cache(tmp_path)

    assert cache.is_dir()
    assert list(cache.iterdir()) == []
    assert _mode(cache) == 0o777


def test_clear_uv_cache_creates_the_dir_when_nothing_existed(tmp_path):
    # No .uv at all yet -- a fresh skeleton before the base image's copy has landed.
    _clear_uv_cache(tmp_path)

    cache = tmp_path / ".uv" / "cache"
    assert cache.is_dir()
    assert list(cache.iterdir()) == []
    assert _mode(cache) == 0o777


def test_clear_uv_cache_leaves_sibling_uv_content_alone(tmp_path):
    (tmp_path / ".uv" / "python").mkdir(parents=True)
    (tmp_path / ".uv" / "python" / "cpython-3.11").write_text("binary")
    (tmp_path / ".uv" / "cache").mkdir()
    (tmp_path / ".uv" / "cache" / "wheel.whl").write_text("data")

    _clear_uv_cache(tmp_path)

    assert (tmp_path / ".uv" / "python" / "cpython-3.11").read_text() == "binary"
    assert list((tmp_path / ".uv" / "cache").iterdir()) == []


def _standalone_manager(tmp_path) -> BakeManager:
    bc = BenchConfig(
        name="x.localhost",
        developer_mode=False,
        admin_tools=False,
        environment_type=FMBenchEnvType.prod,
        root_path=tmp_path / "bench_config.toml",
        image="ghcr.io/acme/mysite",
    )
    mgr = BakeManager(bc, output_handler=MagicMock())
    mgr.docker_client = MagicMock()
    mgr.docker_client.version.return_value = {"Server": {"Arch": "amd64"}}
    return mgr


class _Stop(Exception):
    """Raised once provisioning's downstream steps are reached, so the test can stop the
    real `.bake()` method right after the point it is checking, without having to fake out
    the docker build/push tail end too."""


def test_provision_path_clears_uv_cache_right_after_provisioning(tmp_path, monkeypatch):
    mgr = _standalone_manager(tmp_path)
    mgr.bench_config.apps_list = [AppConfig(name="frappe", repo="frappe/frappe", ref="version-15")]

    monkeypatch.setattr(mgr, "_assert_buildx", lambda: None)

    order: list[str] = []

    def fake_seed(frappe_bench_dir, base_image):
        order.append("seed")
        frappe_bench_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(mgr, "_seed_bench_skeleton", fake_seed)

    def fake_provision(app_manager, apps, **kwargs):
        order.append("provision")
        # Stand in for uv/pip downloads a real provision leaves behind in the build context.
        cache = app_manager.bench_path.joinpath("workspace", "frappe-bench", ".uv", "cache")
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "wheel-abc.whl").write_bytes(b"0" * 2048)

    monkeypatch.setattr(bake_module, "provision", fake_provision)

    real_clear = bake_module._clear_uv_cache
    seen_state = {}

    def spy_clear(frappe_bench_dir):
        order.append("clear_uv_cache")
        real_clear(frappe_bench_dir)
        cache = frappe_bench_dir / ".uv" / "cache"
        seen_state["is_dir"] = cache.is_dir()
        seen_state["empty"] = list(cache.iterdir()) == []
        seen_state["mode"] = stat.S_IMODE(cache.stat().st_mode)

    monkeypatch.setattr(bake_module, "_clear_uv_cache", spy_clear)

    def fake_relocate(frappe_bench_dir):
        order.append("relocate")
        raise _Stop

    monkeypatch.setattr(mgr, "_relocate_assets", fake_relocate)

    with pytest.raises(_Stop):
        mgr.bake()

    assert order == ["seed", "provision", "clear_uv_cache", "relocate"]
    assert seen_state == {"is_dir": True, "empty": True, "mode": 0o777}
