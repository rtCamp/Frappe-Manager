"""Saving a config file keeps what the reader wrote in it, and still retires what the model dropped.

`export_to_toml` used to build a fresh document and overwrite the file, so every comment died on the
next save. The 1.0.0 migration preserves comments with a tomlkit round-trip and then
`set_bench_migration_version` stamped the version through the model and deleted them again, which is
how this was found.

Both halves are pinned here. Preservation on its own would be a regression: the old overwrite is what
made a removed key actually disappear, so a merge that only ever adds would leave retired keys and
deleted tables on disk forever, and the migration would stop meaning anything.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
import tomlkit

from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.site_manager.bench_config import BenchConfig
from frappe_manager.utils import toml_document

_BENCH = 'name = "x.localhost"\ndeveloper_mode = false\nadmin_tools = false\nenvironment = "prod"\n'


def _saved(path, body: str) -> str:
    path.write_text(body)
    BenchConfig.import_from_toml(path).export_to_toml(path)
    return path.read_text()


def test_a_comment_survives_a_save(tmp_path):
    text = _saved(tmp_path / "bench_config.toml", "# owner: platform team\n" + _BENCH)

    assert "# owner: platform team" in text


def test_a_comment_inside_a_table_survives_a_change_to_its_neighbour(tmp_path):
    path = tmp_path / "bench_config.toml"
    path.write_text(_BENCH + "\n[switch]\n# raised after the March incident\nmigrate_timeout = 900\n")

    config = BenchConfig.import_from_toml(path)
    config.upload_limit = "200M"
    config.export_to_toml(path)

    text = path.read_text()
    assert "# raised after the March incident" in text
    assert 'upload_limit = "200M"' in text
    assert "900" in text


def test_a_recognised_field_excluded_from_disk_is_removed(tmp_path):
    """The half that keeps a merge honest. Without it a field the model refuses to write back
    would live on disk forever. `use_uv` is a real `BenchConfig` field (so it is RECOGNISED, not
    an unknown stray -- unlike `[registry]`, which is retained now, see the test below) that is
    always `True` and never read from a file (`NOT_WRITTEN_TO_DISK`), so a hand-written override
    is pruned on the next save rather than round-tripped."""
    text = _saved(tmp_path / "bench_config.toml", _BENCH + "use_uv = false\n")

    assert "use_uv" not in text


def test_an_unrecognised_top_level_key_is_retained_not_removed(tmp_path):
    """Changed contract (Phase 2, widened by Phase 5): `BenchConfig` is `extra="allow"`, so a
    top-level stray now round-trips the same way a nested one already did -- fm never deletes a
    key it does not understand, at any depth. This used to assert the opposite (silent removal).
    `[registry]` (a retired TABLE) and `registry_leftover` (a plain typo) get identical treatment
    here: Phase 5 removed the hand-list (`REMOVED_CONFIG_TABLES`) that used to exempt a retired
    table from this and let it keep being pruned above the other two -- retention plus a
    version-gated warning (see bench_config.py) covers what that hand-list used to, without a
    name having to be listed by hand to get it."""
    text = _saved(
        tmp_path / "bench_config.toml",
        _BENCH + 'registry_leftover = "stale"\n\n[registry]\nuser = "gone"\n',
    )

    assert 'registry_leftover = "stale"' in text
    assert "[registry]" in text
    assert 'user = "gone"' in text


def test_retired_certificate_keys_do_not_come_back(tmp_path):
    body = _BENCH + (
        '\n[[ssl.certificates]]\ndomain = "x.localhost"\nssl_type = "letsencrypt"\n'
        'api_key = "LEAKED"\nstatus = "pending"\ncert_path = "/x"\n'
    )

    text = _saved(tmp_path / "bench_config.toml", body)

    assert "LEAKED" not in text
    assert "status" not in text
    assert "cert_path" not in text


def test_saving_twice_changes_nothing(tmp_path):
    """A save that is not a fixed point would rewrite every bench file on every command."""
    path = tmp_path / "bench_config.toml"
    once = _saved(path, "# keep me\n" + _BENCH)

    BenchConfig.import_from_toml(path).export_to_toml(path)

    assert path.read_text() == once


def test_the_global_config_keeps_comments_and_still_retires_the_old_table(tmp_path):
    path = tmp_path / "fm_config.toml"
    path.write_text('# host notes\nversion = "1.0.0.dev0"\n[cloudflare]\napi_key = "cf_LIVE"\n')

    FMConfigManager.import_from_toml(path).export_to_toml(path)

    text = path.read_text()
    assert "# host notes" in text
    assert "[cloudflare]" not in text
    assert "cf_LIVE" in text


def test_an_unparseable_file_does_not_block_the_write(tmp_path):
    """Refusing to save because of a syntax error elsewhere in the file would be worse than losing
    its comments, and the overwrite this replaced never had that failure mode."""
    path = tmp_path / "bench_config.toml"
    path.write_text("not = = toml [[[\n")

    assert toml_document.load_or_new(path) == tomlkit.document()


def test_a_new_scalar_does_not_fall_under_an_existing_table(tmp_path):
    """The hazard of merging: a bare key appended after a table header belongs to that table on the
    next read, which would silently move config into the wrong place."""
    doc = tomlkit.parse('name = "a"\n\n[switch]\nmigrate = true\n')

    toml_document.apply(doc, {"name": "a", "added": "V", "switch": {"migrate": True}})

    text = tomlkit.dumps(doc)
    assert text.index("added") < text.index("[switch]")
    assert tomlkit.parse(text)["added"] == "V"


def test_a_failed_save_leaves_the_previous_file_intact(tmp_path):
    """The reason `save` exists. `open(path, "w")` truncates before `tomlkit.dumps` is evaluated, so
    a serialisation error, a full disk or a Ctrl-C left a 425-byte bench_config.toml at 0 bytes with
    no copy anywhere, and every later fm command on that bench died."""
    path = tmp_path / "bench_config.toml"
    path.write_text(_BENCH)
    bc = BenchConfig.import_from_toml(path)

    with patch("tomlkit.dumps", side_effect=RuntimeError("disk full")), pytest.raises(RuntimeError):
        bc.export_to_toml(path)

    assert path.read_text() == _BENCH
    assert BenchConfig.import_from_toml(path).name == "x.localhost"


def test_a_failed_save_leaves_no_temp_file_behind(tmp_path):
    path = tmp_path / "bench_config.toml"
    path.write_text(_BENCH)
    bc = BenchConfig.import_from_toml(path)

    with patch("tomlkit.dumps", side_effect=RuntimeError("disk full")), pytest.raises(RuntimeError):
        bc.export_to_toml(path)

    assert [p.name for p in tmp_path.iterdir()] == [path.name]


def test_a_saved_file_is_not_world_readable(tmp_path):
    """It holds DNS API tokens, a GitHub token and the basic-auth password. The temp file is created
    0600 rather than chmod'd after the secrets are already on disk at the process umask."""
    path = tmp_path / "bench_config.toml"

    assert oct(Path(_saved(path, _BENCH) and path).stat().st_mode & 0o777) == "0o600"


def test_a_key_fm_reads_but_never_writes_survives_a_save(tmp_path):
    """`fm bake --config` persists `[[apps]]` and its docstring calls the file the source of truth;
    `admin_pass` is what `fm info` shows for an attached site whose site_config.json has none. Both
    are read by `import_from_toml` and absent from the dump, so the prune deleted them after exactly
    one command."""
    body = 'admin_pass = "kept"\n' + _BENCH + '\n[[apps]]\nname = "hrms"\nrepo = "frappe/hrms"\n'
    text = _saved(tmp_path / "bench_config.toml", body)

    assert "admin_pass" in text
    assert "[[apps]]" in text
    assert tomlkit.parse(text)["apps"][0]["name"] == "hrms"


def test_a_kept_key_is_never_synthesised_when_absent(tmp_path):
    """The other half: fm must not write a secret it did not mint, so a file without `admin_pass`
    must not grow one just because the key is preserved when present."""
    text = _saved(tmp_path / "bench_config.toml", _BENCH)

    assert "admin_pass" not in text
    assert "apps" not in text


def test_apply_unwraps_a_bare_enum_member_to_its_value():
    """tomlkit 0.15.3+ stopped unwrapping a `(str, Enum)` member on assignment, writing its Python
    repr ("ClassName.member") instead of the plain string it mixes in (see the tomlkit pin in
    pyproject.toml); `apply` is the one place this needs fixing for every model field that reaches
    it, not just the ones named in bench_config.py."""
    from enum import Enum

    class _Policy(str, Enum):
        on_failure = "on-failure"

    doc = tomlkit.document()
    toml_document.apply(doc, {"restart_policy": _Policy.on_failure})

    assert tomlkit.dumps(doc) == 'restart_policy = "on-failure"\n'


def test_apply_unwraps_an_enum_member_nested_inside_a_fresh_table():
    """A brand-new nested key (nothing on disk yet to merge against) is assigned WHOLESALE, so the
    unwrap has to recurse into a plain dict/list -- the shape `model_dump()` produces for a new
    `[sites."<site>".database]`-style table -- not just a top-level scalar."""
    from enum import Enum

    class _Engine(str, Enum):
        mariadb = "mariadb"

    doc = tomlkit.document()
    toml_document.apply(doc, {"sites": {"shop.localhost": {"database": {"type": _Engine.mariadb}}}})

    assert doc["sites"]["shop.localhost"]["database"]["type"] == "mariadb"
    assert "_Engine" not in tomlkit.dumps(doc)
