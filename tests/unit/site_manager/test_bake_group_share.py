"""Contract tests for bake's group-share staging step.

`BakeManager._apply_group_share` chmods the staged `frappe-bench` tree `g=u` (so a
container running under a host uid with no account in the image can write through its
supplementary gid-1000 group instead of `update_uid_gid`'s per-file chown walk -- measured
123s/4GB per container at a real uid mismatch, 15.3min under load). It runs on the STAGING
copy, before `_buildx`, so the modes ride inside the single `COPY --chown=frappe:frappe`
layer in runtime.Dockerfile rather than a second `RUN chmod` layer. `.ssh` is left alone:
OpenSSH refuses a group-accessible private key outright.

The marker that tells the entrypoints a baked image took this path is written by
`runtime.Dockerfile` itself (`RUN touch /etc/fm-group-shared`), not by Python.
"""

import stat
from pathlib import Path

from frappe_manager.site_manager.modules.bake import BakeManager


def _bm() -> BakeManager:
    return object.__new__(BakeManager)  # bypass __init__ (no Docker)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def test_group_bits_mirror_owner_bits_on_files_and_dirs(tmp_path):
    """g=u on the whole tree: 0644 files become 0664 and 0755 dirs become 0775."""
    fb = tmp_path / "frappe-bench"
    (fb / "apps" / "frappe").mkdir(parents=True)
    f = fb / "apps" / "frappe" / "hooks.py"
    f.write_text("x")
    f.chmod(0o644)
    d = fb / "apps" / "frappe"
    d.chmod(0o755)

    _bm()._apply_group_share(fb)

    assert _mode(f) == 0o664
    assert _mode(d) == 0o775


def test_bench_root_directory_itself_is_shared_not_just_its_contents(tmp_path):
    """`bench build`/PDF rendering create new top-level entries directly under the bench root
    (`chromium/`, measured) -- that needs the root's OWN write bit, which `os.walk` never visits
    on its starting path."""
    fb = tmp_path / "frappe-bench"
    fb.mkdir()
    fb.chmod(0o755)

    _bm()._apply_group_share(fb)

    assert _mode(fb) == 0o775


def test_group_write_only_bit_added_does_not_touch_user_or_other_bits(tmp_path):
    """Widening only ever adds group bits; user and other bits stay exactly as found (0777 stays 0777)."""
    fb = tmp_path / "frappe-bench"
    fb.mkdir()
    f = fb / "env" / "bin" / "python"
    f.parent.mkdir(parents=True)
    f.write_text("x")
    f.chmod(0o777)

    _bm()._apply_group_share(fb)

    assert _mode(f) == 0o777


def test_directory_with_no_group_or_other_bits_outside_ssh_is_still_widened(tmp_path):
    """A 0700 directory (measured: `sites/<site>/private/...`, `__pycache__`, created by the
    app with a restrictive umask) still needs `g=u` -- unlike a file, its mode guards
    traversal, not secret content, and a container on another uid must be able to enter it."""
    fb = tmp_path / "frappe-bench"
    d = fb / "sites" / "flow.localhost" / "private" / "flow"
    d.mkdir(parents=True)
    d.chmod(0o700)

    _bm()._apply_group_share(fb)

    assert _mode(d) == 0o700 | stat.S_IRWXG


def test_ssh_directory_is_left_untouched(tmp_path):
    """`.ssh` and everything in it keep their 0700/0600 modes -- sshd rejects group-readable keys."""
    fb = tmp_path / "frappe-bench"
    ssh = fb / ".ssh"
    ssh.mkdir(parents=True)
    key = ssh / "id_rsa"
    key.write_text("private")
    key.chmod(0o600)
    ssh.chmod(0o700)

    _bm()._apply_group_share(fb)

    assert _mode(key) == 0o600
    assert _mode(ssh) == 0o700


def test_ssh_nested_under_an_include_destination_is_also_left_untouched(tmp_path):
    """The `.ssh` skip matches the directory name at any depth, not just directly under the bench root."""
    fb = tmp_path / "frappe-bench"
    ssh = fb / "deploy" / ".ssh"
    ssh.mkdir(parents=True)
    key = ssh / "id_ed25519"
    key.write_text("private")
    key.chmod(0o600)

    _bm()._apply_group_share(fb)

    assert _mode(key) == 0o600


def test_symlinks_are_not_chmoded(tmp_path):
    """A symlink has no 'g=u' concept of its own, and chmod follows it to the target by
    default -- the walk must skip it outright rather than silently widening whatever it
    points at."""
    fb = tmp_path / "frappe-bench"
    real = tmp_path / "outside-bench"
    real.mkdir()
    real.chmod(0o700)
    link = fb / "sites" / "assets"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)

    _bm()._apply_group_share(fb)

    assert _mode(real) == 0o700


def test_file_with_no_group_or_other_bits_outside_ssh_keeps_its_mode(tmp_path):
    """An included deploy key dropped outside `.ssh` (a bare `.pem`) is still owner-only;
    only widen a file that already grants someone besides the owner something, never invent
    a new permission."""
    fb = tmp_path / "frappe-bench"
    key = fb / "deploy" / "id_ed25519.pem"
    key.parent.mkdir(parents=True)
    key.write_text("private")
    key.chmod(0o600)

    _bm()._apply_group_share(fb)

    assert _mode(key) == 0o600


def test_already_shared_tree_is_left_alone(tmp_path):
    """Running the step over an already group-shared tree is a no-op (idempotent re-bake)."""
    fb = tmp_path / "frappe-bench"
    fb.mkdir()
    f = fb / "a.txt"
    f.write_text("x")
    f.chmod(0o664)

    _bm()._apply_group_share(fb)

    assert _mode(f) == 0o664
