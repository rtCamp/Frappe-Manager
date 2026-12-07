"""Contract tests for `fm bake --source workspace` (workspace snapshot).

`BakeManager._copy_workspace` filtered-copies a bench's on-disk frappe-bench into
the build context: code + venv + built assets are kept, while dev/site state
(per-site data, its secrets, logs, pids, sockets, caches, .git) is excluded and
the sites files are reseeded clean. `.uv/cache` (B124) is excluded by the same
ignore callback but, unlike logs/pids, must survive as an empty, writable
directory -- runtime points `UV_CACHE_DIR` at it unconditionally.
"""

import json
import stat

from frappe_manager.site_manager.modules.bake import BakeManager


def _make_workspace(root):
    fb = root / "workspace" / "frappe-bench"
    # code + deps + assets we want to keep
    (fb / "apps" / "erpnext").mkdir(parents=True)
    (fb / "apps" / "erpnext" / "hooks.py").write_text("app_name = 'erpnext'")
    (fb / "apps" / "erpnext" / ".git").mkdir()
    (fb / "apps" / "erpnext" / ".git" / "config").write_text("[core]")
    (fb / "apps" / "erpnext" / "__pycache__").mkdir()
    (fb / "apps" / "erpnext" / "__pycache__" / "x.pyc").write_text("bytecode")
    (fb / "env" / "bin").mkdir(parents=True)
    (fb / "env" / "bin" / "python").write_text("#!/workspace/frappe-bench/env/bin/python")
    (fb / ".uv").mkdir()
    (fb / ".uv" / "cpython").write_text("py")
    (fb / ".uv" / "cache").mkdir()
    (fb / ".uv" / "cache" / "wheel-abc123.whl").write_bytes(b"0" * 1024)
    # sites: keep assets/apps.txt/apps.json, drop site data + common_site_config
    sites = fb / "sites"
    sites.mkdir()
    (sites / "apps.txt").write_text("frappe\nerpnext\n")
    (sites / "apps.json").write_text("{}")
    (sites / "assets").mkdir()
    (sites / "assets" / "erpnext.bundle.js").write_text("built")
    (sites / "common_site_config.json").write_text(json.dumps({"db_host": "dev", "encryption_key": "SECRET"}))
    site = sites / "fm.localhost"
    site.mkdir()
    (site / "site_config.json").write_text(json.dumps({"encryption_key": "SITE_SECRET"}))
    # volatile
    (fb / "logs").mkdir()
    (fb / "logs" / "web.log").write_text("noise")
    (fb / "config" / "pids").mkdir(parents=True)
    (fb / "config" / "pids" / "x.pid").write_text("123")
    (fb / "config" / "supervisor.conf").write_text("[program]")
    return fb


def test_copy_keeps_code_venv_assets(tmp_path):
    src = _make_workspace(tmp_path / "bench")
    dest = tmp_path / "ctx" / "frappe-bench"
    BakeManager._copy_workspace(src, dest)

    assert (dest / "apps" / "erpnext" / "hooks.py").read_text() == "app_name = 'erpnext'"
    assert (dest / "env" / "bin" / "python").exists()
    assert (dest / ".uv" / "cpython").exists()
    assert (dest / "sites" / "assets" / "erpnext.bundle.js").read_text() == "built"
    assert (dest / "sites" / "apps.txt").read_text() == "frappe\nerpnext\n"  # real apps.txt preserved
    assert (dest / "sites" / "apps.json").exists()
    assert (dest / "config" / "supervisor.conf").exists()  # config kept (only pids cleared)


def test_copy_excludes_dev_and_site_state(tmp_path):
    src = _make_workspace(tmp_path / "bench")
    dest = tmp_path / "ctx" / "frappe-bench"
    BakeManager._copy_workspace(src, dest)

    # per-site data (with secrets) dropped
    assert not (dest / "sites" / "fm.localhost").exists()
    # common_site_config reseeded clean (no dev secrets)
    assert (dest / "sites" / "common_site_config.json").read_text() == "{}"
    # volatile + vcs + caches excluded
    assert not (dest / "apps" / "erpnext" / ".git").exists()
    assert not (dest / "apps" / "erpnext" / "__pycache__").exists()
    assert list((dest / "logs").iterdir()) == []
    assert list((dest / "config" / "pids").iterdir()) == []


def test_copy_reseeds_appstxt_when_missing(tmp_path):
    src = tmp_path / "bench" / "workspace" / "frappe-bench"
    (src / "sites").mkdir(parents=True)
    (src / "apps").mkdir()
    dest = tmp_path / "ctx" / "frappe-bench"
    BakeManager._copy_workspace(src, dest)
    assert (dest / "sites" / "apps.txt").read_text() == "frappe\n"
    assert (dest / "sites" / "common_site_config.json").read_text() == "{}"


def test_copy_never_follows_a_symlinked_site_dir(tmp_path):
    """A site's own directory under `sites/` is excluded by name at copytree's `ignore`, before
    any entry inside it is ever stat'd or opened -- so a bench whose `sites/<site>` is a symlink
    to shared storage is simply skipped, never followed, never partially copied.
    """
    src = _make_workspace(tmp_path / "bench")
    shared = tmp_path / "shared" / "linked.localhost"
    shared.mkdir(parents=True)
    (shared / "site_config.json").write_text(json.dumps({"encryption_key": "SHARED_SECRET"}))
    (src / "sites" / "linked.localhost").symlink_to(shared, target_is_directory=True)

    dest = tmp_path / "ctx" / "frappe-bench"
    BakeManager._copy_workspace(src, dest)

    assert (dest / "sites" / "common_site_config.json").read_text() == "{}"
    assert (dest / "sites" / "apps.txt").read_text() == "frappe\nerpnext\n"
    assert (dest / "sites" / "assets" / "erpnext.bundle.js").read_text() == "built"
    # Never copied, so there is nothing at dest to be a link or a directory.
    assert not (dest / "sites" / "linked.localhost").exists()
    assert not (dest / "sites" / "fm.localhost").exists()


def test_copy_never_reads_a_large_site_file(tmp_path, monkeypatch):
    """Peak staging disk use during a bake is the code+assets size, not the whole bench: a
    site's private file must never be read off disk, let alone copied, in the first place.
    """
    from frappe_manager.site_manager.modules import bake as bake_module

    src = _make_workspace(tmp_path / "bench")
    private = src / "sites" / "fm.localhost" / "private" / "files"
    private.mkdir(parents=True)
    big = private / "backup.sql"
    big.write_bytes(b"0" * (1024 * 1024))  # stand-in for a huge backup/upload

    copied: list[str] = []
    real_copy2 = bake_module.shutil.copy2

    def spy_copy2(src_path, dst_path, *args, **kwargs):
        copied.append(str(src_path))
        return real_copy2(src_path, dst_path, *args, **kwargs)

    monkeypatch.setattr(bake_module.shutil, "copy2", spy_copy2)

    dest = tmp_path / "ctx" / "frappe-bench"
    BakeManager._copy_workspace(src, dest)

    assert str(big) not in copied
    assert not (dest / "sites" / "fm.localhost").exists()


def test_copy_excludes_uv_cache_contents_but_keeps_dir_writable(tmp_path):
    """B124: `.uv/cache` is pure uv download scratch (hundreds of MB on a real bench) and must
    never ride into the image, but the directory itself has to exist and stay writable -- every
    bench's `UV_CACHE_DIR` (bench_app.py) points straight at it, with no existence check first.
    """
    src = _make_workspace(tmp_path / "bench")
    dest = tmp_path / "ctx" / "frappe-bench"
    BakeManager._copy_workspace(src, dest)

    cache = dest / ".uv" / "cache"
    assert cache.is_dir()
    assert list(cache.iterdir()) == []
    assert stat.S_IMODE(cache.stat().st_mode) == 0o777
    assert (dest / ".uv" / "cpython").read_text() == "py"  # non-cache .uv content kept


def test_copy_never_reads_uv_cache_contents(tmp_path, monkeypatch):
    """Same peak-disk-use guarantee as the large site file: the wheel cache is excluded at
    copytree's `ignore`, never read off disk at all."""
    from frappe_manager.site_manager.modules import bake as bake_module

    src = _make_workspace(tmp_path / "bench")
    copied: list[str] = []
    real_copy2 = bake_module.shutil.copy2

    def spy_copy2(src_path, dst_path, *args, **kwargs):
        copied.append(str(src_path))
        return real_copy2(src_path, dst_path, *args, **kwargs)

    monkeypatch.setattr(bake_module.shutil, "copy2", spy_copy2)

    dest = tmp_path / "ctx" / "frappe-bench"
    BakeManager._copy_workspace(src, dest)

    assert not any(".uv/cache" in p or ".uv\\cache" in p for p in copied)


def test_copy_creates_uv_cache_when_source_never_had_one(tmp_path):
    """A bench that never ran uv has no `.uv` at all; the copy still has to leave an empty,
    writable `.uv/cache` behind, since runtime needs it unconditionally."""
    src = tmp_path / "bench" / "workspace" / "frappe-bench"
    src.mkdir(parents=True)
    (src / "apps").mkdir()
    dest = tmp_path / "ctx" / "frappe-bench"

    BakeManager._copy_workspace(src, dest)

    cache = dest / ".uv" / "cache"
    assert cache.is_dir()
    assert list(cache.iterdir()) == []
    assert stat.S_IMODE(cache.stat().st_mode) == 0o777
