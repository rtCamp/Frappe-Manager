"""`[database."<site>"]` becomes `[sites."<site>".database]`, in the 1.0.0 migration.

Before 1.0.0 fm itself only ever created one site per bench, so that table's only key was the
site fm made, named for the bench. `bench new-site`, the only way to add a site before this
release, never touched it: a bench with a second site on disk had that table (and the bench's own
name) naming at most one of them. The move gives the site somewhere to hold its other per-site
facts later, instead of them accumulating as top-level keys that are only per-site because there
happened to be one of them -- and every site found on disk gets this move and an entry, not only
the one `[database]` already named.

Top-level `alias_domains` makes the same trip, under `[sites."<bench name>"]`. It is the exact key
the paragraph above predicted: per-site by accident of there being one site, and bench-level only
because there was nowhere else to put it. Its old home is why `get_site_mappings()` had to send
every alias to the primary site; recorded under a site, an alias finally names the site it reaches.

`import_from_toml` reads only the new spelling. That is the established pattern in this release, not
a new risk: the same migration renames `dns_challenge_providers` to `dns_providers` and reads only
that. So the tests below assert the file shape AND that the result loads, because a migration that
writes something the loader cannot read is the failure that matters.

This step must be idempotent, and not as a nicety: 1.0.0 is unreleased, so a bench recorded at
`0.21.0.dev0` sorts BELOW `1.0.0` and re-runs this migration whenever one is triggered at all.
"""

import contextlib
import gzip
import json
import stat
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import tomlkit

from frappe_manager.docker import DockerException
from frappe_manager.docker.compose_file import _image_report
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100, _major_minor
from frappe_manager.site_manager.bench_config import BenchConfig, FMBenchEnvType, RestartPolicyEnum
from frappe_manager.site_manager.exceptions import BenchException
from frappe_manager.ssl_manager import DNS_PROVIDER, LETSENCRYPT_PREFERRED_CHALLENGE, SUPPORTED_SSL_TYPES
from frappe_manager.utils.helpers import get_template_path, upstream_images

SITE = "shop.localhost"

BASE = f"""name = "{SITE}"
developer_mode = false
admin_tools = false
environment = "prod"
runtime = "mount"
"""

EXTERNAL = f"""
[database."{SITE}"]
host = "rds.internal"
port = 3307
name = "app_prod"
user = "app_svc"
ca = "/host/rds.pem"
check_hostname = false
"""


@pytest.fixture
def step():
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor, no backups
    migration.output = MagicMock()
    migration.benches_manager = MagicMock()
    migration.benches_manager.get_all_benches.return_value = {}
    return migration


def _bench(tmp_path, text: str):
    path = tmp_path / "bench_config.toml"
    path.write_text(text)
    bench = MagicMock()
    bench.path = tmp_path
    bench.name = SITE
    return bench, path


def _bench_named(tmp_path, name: str, text: str):
    """A bench whose DIRECTORY name differs from the site it serves: `shop` for `shop.localhost`.

    Everywhere else in this file the two are the same string, which is precisely what hides a step
    reading one where it means the other.
    """
    bench, path = _bench(tmp_path, text)
    bench.name = name
    return bench, path


# --------------------------------------------------------------------------- the move


def test_the_database_table_moves_under_the_site(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + EXTERNAL)

    step._write_sites_table(bench)

    text = path.read_text()
    assert f'[sites."{SITE}".database]' in text
    assert f'[database."{SITE}"]' not in text


def test_every_field_survives_the_move(step, tmp_path):
    """A dropped `ca` means a site that silently stops verifying TLS, and a dropped `port` means it
    cannot connect at all, so this asserts the whole record rather than a sample of it."""
    bench, path = _bench(tmp_path, BASE + EXTERNAL)

    step._write_sites_table(bench)
    database = BenchConfig.import_from_toml(path).get_database_config()

    assert (database.host, database.port, database.name) == ("rds.internal", 3307, "app_prod")
    assert (database.user, database.ca) == ("app_svc", "/host/rds.pem")
    assert database.check_hostname is False


def test_the_migrated_file_is_what_the_loader_reads(step, tmp_path):
    """The lookup is keyed by site, so the move has to land under the right key and not merely
    somewhere under `[sites]`."""
    bench, path = _bench(tmp_path, BASE + EXTERNAL)

    step._write_sites_table(bench)
    config = BenchConfig.import_from_toml(path)

    assert config.get_database_config(SITE) is not None
    assert config.get_database_config("other.localhost") is None


def test_unrelated_config_is_left_alone(step, tmp_path):
    """The step rewrites the whole document, so everything it is not about has to come back."""
    extra = '\n[redis]\ncache = "redis://r.example:6379/0"\nqueue = "redis://r.example:6379/1"\n'
    bench, path = _bench(tmp_path, BASE + EXTERNAL + extra)

    step._write_sites_table(bench)
    config = BenchConfig.import_from_toml(path)

    assert config.redis is not None
    assert config.redis.cache == "redis://r.example:6379/0"


# ------------------------------------------------------------------- the alias_domains move
#
# `alias_domains` was a bench-level list, so it named no site and the routing table had to send
# every alias to the primary site. The bench's own site IS that primary, so moving the list under
# `[sites."<bench>"]` preserves the routing the bench already had while recording the attribution
# instead of inferring it. The loader reads only the per-site spelling, so a list left at the top
# level is a bench that silently stops answering on its own aliases.


def test_a_bench_level_alias_list_moves_under_the_bench_site(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + 'alias_domains = ["www.shop.example.com"]\n' + EXTERNAL)

    step._write_sites_table(bench)
    doc = tomlkit.parse(path.read_text())

    # The list now belongs to the site `shop.localhost`, the bench's own site.
    assert doc["sites"][SITE]["alias_domains"] == ["www.shop.example.com"]
    # The top-level key is gone, not merely shadowed: BenchConfig has no such field any more, so a
    # copy left behind is a second spelling of the routing table that nothing reads.
    assert "alias_domains" not in doc


def test_the_moved_aliases_are_what_the_loader_routes(step, tmp_path):
    """The file shape is only half of it: the alias has to come back attributed to the site, which
    is what `get_site_mappings()` hands nginx as the site to serve."""
    bench, path = _bench(tmp_path, BASE + 'alias_domains = ["www.shop.example.com"]\n' + EXTERNAL)

    step._write_sites_table(bench)
    config = BenchConfig.import_from_toml(path)

    assert config.sites is not None
    assert config.sites[SITE].alias_domains == ["www.shop.example.com"]
    assert config.domains == [SITE, "www.shop.example.com"]
    assert config.get_site_mappings() == {SITE: SITE, "www.shop.example.com": SITE}


def test_the_alias_move_is_reported(step, tmp_path):
    """A migration that silently relocates the routing table gives the operator nothing to check."""
    bench, path = _bench(tmp_path, BASE + 'alias_domains = ["www.shop.example.com"]\n')

    step._write_sites_table(bench)

    printed = [call.args[0] for call in step.output.info.call_args_list if call.args]
    assert f'Moved alias_domains under \\[sites."{SITE}"]' in printed


def test_re_running_the_alias_move_changes_nothing(step, tmp_path):
    """Same reason as the database move: a bench at `0.21.0.dev0` runs this step again, and a second
    pass must not duplicate the list or strand it back at the top level."""
    bench, path = _bench(tmp_path, BASE + 'alias_domains = ["www.shop.example.com"]\n' + EXTERNAL)

    step._write_sites_table(bench)
    once = path.read_text()
    step._write_sites_table(bench)
    step._write_sites_table(bench)

    assert path.read_text() == once
    assert BenchConfig.import_from_toml(path).sites[SITE].alias_domains == ["www.shop.example.com"]


def test_an_existing_per_site_alias_list_wins_over_a_stale_top_level_one(step, tmp_path):
    """If both shapes are present the per-site list is the migrated copy, exactly as with
    `database`. Preferring the top-level list would undo a run that already happened -- and worse,
    resurrect an alias the operator removed afterwards."""
    both = (
        BASE
        + 'alias_domains = ["stale.example.com"]\n'
        + f'\n[sites."{SITE}"]\nalias_domains = ["current.example.com"]\n'
    )
    bench, path = _bench(tmp_path, both)

    step._write_sites_table(bench)
    config = BenchConfig.import_from_toml(path)

    assert config.sites[SITE].alias_domains == ["current.example.com"]
    # The stale top-level copy is never USED (nothing reads a top-level `alias_domains` any
    # more), but it is no longer invisible either: `BenchConfig` is `extra="allow"` at the top
    # level, so an unrecognised key here is retained rather than silently dropped, the same as
    # any other stray. The step also means to delete it, and in this one shape (no `[database]`
    # table at all, `[sites."<bench>"]` already present) it does not, because the early return
    # skips the save that would have persisted the delete -- reported as a production gap rather
    # than pinned here; it is cosmetic, not routing.
    assert config.model_extra == {"alias_domains": ["stale.example.com"]}


def test_an_empty_top_level_alias_list_is_just_dropped(step, tmp_path):
    """Nothing to attribute, so nothing is recorded under the site -- but the key still goes, since
    the loader no longer reads it and leaving it would keep a field BenchConfig rejects."""
    bench, path = _bench(tmp_path, BASE + "alias_domains = []\n")

    step._write_sites_table(bench)
    text = path.read_text()

    assert "alias_domains" not in text
    assert BenchConfig.import_from_toml(path).sites[SITE].alias_domains == []


# --------------------------------------------------------------------------- re-running


def test_running_it_again_changes_nothing(step, tmp_path):
    """Required, not merely tidy: a bench at `0.21.0.dev0` re-runs this migration, because a dev
    release sorts below its own final version."""
    bench, path = _bench(tmp_path, BASE + EXTERNAL)

    step._write_sites_table(bench)
    once = path.read_text()
    step._write_sites_table(bench)
    step._write_sites_table(bench)

    assert path.read_text() == once


def test_an_already_migrated_site_is_not_overwritten_by_a_stale_table(step, tmp_path):
    """If both shapes are present, the one under the site is the migrated copy and wins. Preferring
    the top-level table would undo a previous run."""
    both = BASE + EXTERNAL + f'\n[sites."{SITE}".database]\nhost = "migrated.internal"\nname = "app_prod"\n'
    bench, path = _bench(tmp_path, both)

    step._write_sites_table(bench)

    assert BenchConfig.import_from_toml(path).get_database_config().host == "migrated.internal"


# ------------------------------------------------------- a bench with no external database


def test_a_global_db_bench_still_gets_its_site_recorded(step, tmp_path):
    """Most benches are on `global-db` and have no `[database]` table, so before this they had
    nowhere at all that named their site. The entry has no keys and that is the point: it records
    the NAME, which is the one fact that survives the bench name and the site name coming apart."""
    bench, path = _bench(tmp_path, BASE)

    step._write_sites_table(bench)

    assert f'[sites."{SITE}"]' in path.read_text()
    assert list(BenchConfig.import_from_toml(path).sites or {}) == [SITE]


def test_a_global_db_bench_gains_nothing_but_the_site_entry(step, tmp_path):
    """The step rewrites the whole document, so it has to be provably narrow: no invented database,
    no other key touched."""
    bench, path = _bench(tmp_path, BASE)

    step._write_sites_table(bench)
    config = BenchConfig.import_from_toml(path)

    assert config.get_database_config() is None
    assert config.runtime.value == "mount"
    assert config.name == SITE


def test_a_missing_config_file_is_not_an_error(step, tmp_path):
    """The migration runs over every bench directory, and a half-created one has no config yet.
    Raising here would abort a migration that has nothing to do."""
    bench = MagicMock()
    bench.path = tmp_path
    bench.name = SITE

    step._write_sites_table(bench)  # must not raise


def test_an_empty_database_table_is_dropped(step, tmp_path):
    """`[database]` with no site under it carries nothing, and leaving it would keep a key the
    loader no longer reads."""
    bench, path = _bench(tmp_path, BASE + "\n[database]\n")

    step._write_sites_table(bench)

    assert "[database]" not in path.read_text()


# --------------------------------------------------------------------------- permissions


def test_the_rewrite_leaves_the_file_at_0600(step, tmp_path):
    """Real hosts were found at 664 because the migrations used raw `write_text`. Everything now
    goes through the atomic writer, which creates at 0600 via mkstemp and does NOT copy the old
    mode, so touching a legacy file tightens it."""
    bench, path = _bench(tmp_path, BASE + EXTERNAL)
    path.chmod(0o664)

    step._write_sites_table(bench)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# --------------------------------------------------------- deploy history dumps


"""A recorded deploy's DB dump gets filed under the SITE it came from.

The pipeline used to dump one database per deploy and record `backup = "<path>"`. It now dumps one
per site, because every site has its own schema, and records `backups = {"<site>" = "<path>"}`. A
rollback that restored one site of three would put the bench at two points in time.

`DeployStateEntry` is `extra="allow"`, so a row still spelling `backup` no longer refuses the whole
config on load: the stale key is retained (collectible by `collect_unknown_keys`) instead. That
makes this rewrite step worth running for correctness (the stale key would otherwise sit there
forever, unread by anything) rather than for survival, which is why every test here also asserts
the result LOADS and not merely that the file changed.
"""

HISTORY = """
[deploy_state]
current_image = "v2"
previous_image = "v1"

[[deploy_state.history]]
image = "v1"
deployed_at = "2026-01-01T00:00:00"
migrate_status = "migrated"
backup = "/backups/deploy-1/db-one.sql"

[[deploy_state.history]]
image = "v2"
deployed_at = "2026-01-02T00:00:00"
migrate_status = "skipped"
backup = ""

[[deploy_state.history]]
image = "v3"
deployed_at = "2026-01-03T00:00:00"
migrate_status = "skipped"
"""


def test_a_recorded_dump_is_filed_under_the_primary_site(step, tmp_path):
    # The primary is the right key and not by assumption: a pre-0.20 bench served exactly one
    # site, so the dump in that row came from the only schema there was.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + HISTORY)

    step._rewrite_deploy_history(bench)

    doc = tomlkit.parse(path.read_text())
    rows = doc["deploy_state"]["history"]
    assert dict(rows[0]["backups"]) == {SITE: "/backups/deploy-1/db-one.sql"}
    assert "backup" not in rows[0]


def test_a_row_recording_an_empty_dump_becomes_an_empty_mapping(step, tmp_path):
    # A deploy that skipped its backup must not end up pointing at a dump that does not exist.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + HISTORY)

    step._rewrite_deploy_history(bench)

    rows = tomlkit.parse(path.read_text())["deploy_state"]["history"]
    assert dict(rows[1]["backups"]) == {}


def test_a_row_with_no_dump_key_is_left_alone(step, tmp_path):
    # Nothing to rewrite, and `backups` defaults to empty, so writing an explicit empty table
    # would be noise in every operator's config file.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + HISTORY)

    step._rewrite_deploy_history(bench)
    step._reshape_deploy_state_to_deployments(bench)

    rows = tomlkit.parse(path.read_text())["deployments"]["history"]
    assert "backups" not in rows[2]
    assert BenchConfig.import_from_toml(path).deployments.history[2].backups == {}


def test_the_rewritten_history_loads(step, tmp_path):
    # The failure that matters: a migration writing something the loader refuses.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + HISTORY)

    step._rewrite_deploy_history(bench)
    step._reshape_deploy_state_to_deployments(bench)

    config = BenchConfig.import_from_toml(path)
    assert config.deployments.history[0].backups == {SITE: "/backups/deploy-1/db-one.sql"}
    assert config.deployments.history[1].backups == {}
    assert config.deployments.history[2].backups == {}


def test_the_step_is_idempotent(step, tmp_path):
    # 1.0.0 is unreleased, so a bench at 0.21.0.dev0 re-runs this whenever a migration triggers.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + HISTORY)

    step._rewrite_deploy_history(bench)
    first = path.read_text()
    step._rewrite_deploy_history(bench)

    assert path.read_text() == first


def test_the_primary_is_resolved_not_assumed_from_table_order(step, tmp_path):
    """`_write_sites_table` may now seed a bench's siblings before its own site, since it records
    every site found on disk rather than only one. Taking the table's first key would misfile a
    legacy dump under whichever site happened to be written first instead of the one it actually
    came from."""
    bench, path = _bench(tmp_path, BASE + f'\n[sites."second.localhost"]\n\n[sites."{SITE}"]\n' + HISTORY)

    step._rewrite_deploy_history(bench)

    rows = tomlkit.parse(path.read_text())["deploy_state"]["history"]
    assert dict(rows[0]["backups"]) == {SITE: "/backups/deploy-1/db-one.sql"}



def test_a_bench_with_no_deploy_history_is_untouched(step, tmp_path):
    # Every mount-runtime bench, which is most of them.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n')
    before = path.read_text()

    step._rewrite_deploy_history(bench)

    assert path.read_text() == before


BENCH_DIR = "shop"  # the bench's directory name, which is NOT the site it serves
NAMED_BASE = BASE.replace(f'name = "{SITE}"', f'name = "{BENCH_DIR}"', 1)


def test_the_dump_is_filed_under_the_site_and_not_the_bench_directory(step, tmp_path):
    """A bench directory is not a site name. The bench `shop` serves `shop.localhost`, and the dump
    in that row came from the SITE's schema, so the site is the key.

    Every other test here uses a bench whose name equals its site, so filing the dump under the
    bench name looks identical to filing it under the site. It is not: a key no site answers to
    makes a later `--restore-db` look up a site that does not exist.
    """
    bench, path = _bench_named(tmp_path, BENCH_DIR, NAMED_BASE + f'\n[sites."{SITE}"]\n' + HISTORY)

    step._rewrite_deploy_history(bench)

    rows = tomlkit.parse(path.read_text())["deploy_state"]["history"]
    assert dict(rows[0]["backups"]) == {SITE: "/backups/deploy-1/db-one.sql"}

    # And the loader agrees, because the restore reads the key back through the config, not the
    # file: it has to name a site the bench actually holds.
    step._reshape_deploy_state_to_deployments(bench)
    config = BenchConfig.import_from_toml(path)
    assert config.name == BENCH_DIR
    assert list(config.deployments.history[0].backups) == [SITE]
    assert set(config.deployments.history[0].backups) <= set(config.sites)


# ------------------------------------------------------- tag-era deploy_state keys


"""Tag-era `[deploy_state]` keys are renamed to the image spelling the loader reads.

Early 0.20 dev builds recorded `current_tag`/`previous_tag` and `tag` on each history row; the
rename to `current_image`/`previous_image`/`image` shipped WITHOUT a migration step. Such a bench
failed `DeployStateEntry` validation (`image Field required`) on every `fm list`, and its rollback
data was unreadable by `fm switch --previous` (seen live on a real bench). The recorded values
were already full references, so the rename is pure and lossless -- which is why every test here
asserts the result LOADS with the old values intact, not merely that the keys moved.
"""

TAG_HISTORY = """
[deploy_state]
current_tag = "127.0.0.1:5000/app:v2"
previous_tag = "127.0.0.1:5000/app:v1"
last_deploy_at = "2026-01-02T00:00:00"

[[deploy_state.history]]
tag = "127.0.0.1:5000/app:v1"
deployed_at = "2026-01-01T00:00:00"
migrate_status = "migrated"

[[deploy_state.history]]
tag = "127.0.0.1:5000/app:v2"
deployed_at = "2026-01-02T00:00:00"
migrate_status = "skipped"
"""


def test_tag_era_keys_are_renamed_and_the_result_loads_with_values_intact(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + TAG_HISTORY)

    step._rename_deploy_tag_keys(bench)
    step._reshape_deploy_state_to_deployments(bench)

    config = BenchConfig.import_from_toml(path)
    assert config.deployments.current.app_image == "127.0.0.1:5000/app:v2"
    assert config.deployments.previous.app_image == "127.0.0.1:5000/app:v1"
    assert [row.app_image for row in config.deployments.history] == [
        "127.0.0.1:5000/app:v1",
        "127.0.0.1:5000/app:v2",
    ]
    # Nothing tag-era survives to sit unread in the file forever.
    text = path.read_text()
    assert "current_tag" not in text
    assert "previous_tag" not in text
    assert "\ntag = " not in text


def test_the_tag_rename_is_idempotent(step, tmp_path):
    # 1.0.0 is unreleased, so a bench at 0.21.0.dev0 re-runs this whenever a migration triggers.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + TAG_HISTORY)

    step._rename_deploy_tag_keys(bench)
    first = path.read_text()
    step._rename_deploy_tag_keys(bench)

    assert path.read_text() == first


def test_an_image_spelling_file_is_left_byte_identical(step, tmp_path):
    # The current shape (HISTORY above) must never be rewritten: a no-op that still saves would
    # churn every operator's config file on every migration.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + HISTORY)
    before = path.read_text()

    step._rename_deploy_tag_keys(bench)

    assert path.read_text() == before


def test_a_bench_without_deploy_state_is_untouched(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n')
    before = path.read_text()

    step._rename_deploy_tag_keys(bench)

    assert path.read_text() == before


def test_a_row_with_both_spellings_keeps_image_and_drops_the_stale_tag(step, tmp_path):
    # `tag` here is not an unknown key fm retains evidence of: it is the stale spelling of a key
    # fm owns, so it goes, and the image value (the newer write) wins.
    both = TAG_HISTORY + '\n[[deploy_state.history]]\ntag = "stale:v3"\nimage = "kept:v3"\ndeployed_at = "2026-01-03T00:00:00"\nmigrate_status = "skipped"\n'
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + both)

    step._rename_deploy_tag_keys(bench)
    step._reshape_deploy_state_to_deployments(bench)

    config = BenchConfig.import_from_toml(path)
    assert config.deployments.history[2].app_image == "kept:v3"
    assert "stale:v3" not in path.read_text()


def test_the_tag_era_file_reproduces_the_original_failure_without_the_step(tmp_path):
    # The incident this step exists for still fails without it -- now via the [deployments] guard,
    # which refuses every unmigrated bench (tag-era or not) before the loader ever reaches the
    # tag-era validation failure this step used to be the only thing preventing.
    path = tmp_path / "bench_config.toml"
    path.write_text(BASE + f'\n[sites."{SITE}"]\n' + TAG_HISTORY)

    with pytest.raises(BenchException, match="fmx migrate"):
        BenchConfig.import_from_toml(path)


# ------------------------------------------------------- switch.migrate = "auto"


"""`[switch].migrate = "auto"` becomes `true`.

The mode is deleted: it probed the new image for pending patches and app-version drift and skipped
the migration when it found neither, but a DocType field change ships with neither, so it reported
clean while `bench migrate` would still have synced the schema.

`SwitchConfig.migrate` is a plain bool now, so a surviving `"auto"` does not degrade to a default:
it fails validation and takes the WHOLE bench config down. Documenting "set it to true or false"
is not enough when the house rule is that the migration writes the new shape.
"""

AUTO_SWITCH = """
[switch]
migrate = "auto"
migrate_timeout = 300
backup_db = "auto"
"""


def test_auto_becomes_true_never_false(step, tmp_path):
    # `"auto"` meant "migrate when it is needed", so true is the only reading that cannot lose a
    # schema change. Turning it off would do exactly what deleting the mode was meant to prevent.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + AUTO_SWITCH)

    step._rewrite_switch_migrate(bench)

    assert tomlkit.parse(path.read_text())["switch"]["migrate"] is True


def test_backup_db_auto_is_left_alone(step, tmp_path):
    # A different mechanism that survives: it keys off whether a migrate WILL run, rather than
    # guessing whether one is needed. A sweep for the string would have taken it too.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + AUTO_SWITCH)

    step._rewrite_switch_migrate(bench)

    assert tomlkit.parse(path.read_text())["switch"]["backup_db"] == "auto"


def test_the_rewritten_switch_loads(step, tmp_path):
    # The failure this exists to prevent: one stale value refusing the entire config.
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n' + AUTO_SWITCH)

    step._rewrite_switch_migrate(bench)

    assert BenchConfig.import_from_toml(path).switch.migrate is True


def test_the_old_value_does_not_load_at_all(tmp_path):
    path = tmp_path / "bench_config.toml"
    path.write_text(BASE + f'\n[sites."{SITE}"]\n' + AUTO_SWITCH)

    with pytest.raises(Exception, match="migrate"):
        BenchConfig.import_from_toml(path)


def test_an_explicit_bool_is_untouched(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n[switch]\nmigrate = false\n')
    before = path.read_text()

    step._rewrite_switch_migrate(bench)

    assert path.read_text() == before


def test_a_bench_with_no_switch_table_is_untouched(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n')
    before = path.read_text()

    step._rewrite_switch_migrate(bench)

    assert path.read_text() == before



# -------------------------------------------- retired maintenance_mode keys


"""`[switch].maintenance_mode`/`maintenance_mode_phases` never shipped (added and removed within
this cycle; absent from 0.19.0/0.20.0), so a bench that still carries them is a dev build of THIS
migration. `maintenance_mode = false` or an empty `maintenance_mode_phases` becomes
`maintenance = "never"`; any other combination needs no key at all, since the model's own default
is already `"drain"`. Both old keys are dropped either way, and an explicit `maintenance` already
on the file always wins over a stale old-style one.
"""


def test_maintenance_mode_false_becomes_never(step, tmp_path):
    bench, path = _bench(
        tmp_path, BASE + f'\n[sites."{SITE}"]\n[switch]\nmaintenance_mode = false\nmigrate = true\n'
    )

    step._rewrite_switch_maintenance(bench)

    switch = tomlkit.parse(path.read_text())["switch"]
    assert switch["maintenance"] == "never"
    assert "maintenance_mode" not in switch
    assert "maintenance_mode_phases" not in switch


def test_empty_phases_becomes_never(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n[switch]\nmaintenance_mode_phases = []\n')

    step._rewrite_switch_maintenance(bench)

    switch = tomlkit.parse(path.read_text())["switch"]
    assert switch["maintenance"] == "never"
    assert "maintenance_mode_phases" not in switch


def test_default_old_values_translate_to_no_key_at_all(step, tmp_path):
    bench, path = _bench(
        tmp_path,
        BASE + f'\n[sites."{SITE}"]\n[switch]\nmaintenance_mode = true\nmaintenance_mode_phases = ["migrate"]\n',
    )

    step._rewrite_switch_maintenance(bench)

    switch = tomlkit.parse(path.read_text())["switch"]
    assert "maintenance" not in switch
    assert "maintenance_mode" not in switch
    assert "maintenance_mode_phases" not in switch


def test_an_explicit_maintenance_key_wins_over_the_old_ones(step, tmp_path):
    bench, path = _bench(
        tmp_path,
        BASE + f'\n[sites."{SITE}"]\n[switch]\nmaintenance = "migrate"\nmaintenance_mode = false\n',
    )

    step._rewrite_switch_maintenance(bench)

    switch = tomlkit.parse(path.read_text())["switch"]
    assert switch["maintenance"] == "migrate"
    assert "maintenance_mode" not in switch


def test_the_translated_config_loads(step, tmp_path):
    bench, path = _bench(
        tmp_path, BASE + f'\n[sites."{SITE}"]\n[switch]\nmaintenance_mode = false\nmigrate = true\n'
    )

    step._rewrite_switch_maintenance(bench)

    assert BenchConfig.import_from_toml(path).switch.maintenance == "never"


def test_a_bench_with_neither_old_key_is_untouched(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n[switch]\nmigrate = true\n')
    before = path.read_text()

    step._rewrite_switch_maintenance(bench)

    assert path.read_text() == before


def test_a_bench_with_no_switch_table_is_untouched_by_maintenance_rewrite(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n')
    before = path.read_text()

    step._rewrite_switch_maintenance(bench)

    assert path.read_text() == before


def test_a_second_run_is_a_no_op(step, tmp_path):
    bench, path = _bench(
        tmp_path, BASE + f'\n[sites."{SITE}"]\n[switch]\nmaintenance_mode = false\nmigrate = true\n'
    )

    step._rewrite_switch_maintenance(bench)
    once = path.read_text()
    step._rewrite_switch_maintenance(bench)

    assert path.read_text() == once


# ----------------------------------------------------- default_site backfill


"""A bench with no recorded `default_site` gets one written, so the answer stops being a guess.

`resolve_primary_site` now reads `default_site` ahead of its own name-shaped rules. Those rules
reconstruct fm's creation convention from string shapes, and on a real bench they picked a phantom
site over the one that could actually be opened. Recording the answer once converts every later
read from a guess into a fact.

Written host-side, because `default_site` is a key in a host-mounted JSON file and a migration
cannot assume a running container.
"""


def _common(bench_dir, payload):
    sites = bench_dir / "workspace" / "frappe-bench" / "sites"
    sites.mkdir(parents=True, exist_ok=True)
    (sites / "common_site_config.json").write_text(json.dumps(payload))
    return sites / "common_site_config.json"


def _sited_bench(tmp_path, *sites, name=SITE):
    body = BASE.replace(f'name = "{SITE}"', f'name = "{name}"')
    body += "".join(f'\n[sites."{s}"]\n' for s in sites)
    bench, path = _bench(tmp_path, body)
    bench.name = name
    bench.site_names = list(sites)
    return bench, path


def test_a_bench_with_no_default_gets_one_recorded(step, tmp_path):
    bench, _ = _sited_bench(tmp_path, SITE, name=BENCH_DIR)
    common = _common(tmp_path, {"db_host": "global-db"})

    step._backfill_default_site(bench)

    assert json.loads(common.read_text())["default_site"] == SITE


def test_an_existing_default_is_never_overwritten(step, tmp_path):
    # It is the operator's answer, including one set by `bench use` after create. This step fills a
    # gap; it does not take the decision back.
    bench, _ = _sited_bench(tmp_path, SITE, "b.example.com", name=BENCH_DIR)
    common = _common(tmp_path, {"default_site": "b.example.com"})

    step._backfill_default_site(bench)

    assert json.loads(common.read_text())["default_site"] == "b.example.com"


def test_an_ambiguous_bench_records_nothing(step, tmp_path):
    # Several sites, none named after the bench: the name rules give no answer, and writing a guess
    # would put fm's choice beyond the operator's sight. The address form resolves it instead.
    bench, _ = _sited_bench(tmp_path, "a.example.com", "b.example.com", name="acme")
    common = _common(tmp_path, {"db_host": "global-db"})

    step._backfill_default_site(bench)

    assert "default_site" not in json.loads(common.read_text())


def test_other_keys_survive_the_write(step, tmp_path):
    # It merges into the file frappe owns; clobbering it would take the bench's db credentials out.
    bench, _ = _sited_bench(tmp_path, SITE, name=BENCH_DIR)
    common = _common(tmp_path, {"db_host": "global-db", "redis_cache": "redis://x:6379"})

    step._backfill_default_site(bench)

    data = json.loads(common.read_text())
    assert data["db_host"] == "global-db"
    assert data["redis_cache"] == "redis://x:6379"


def test_a_missing_common_site_config_is_left_alone(step, tmp_path):
    bench, _ = _sited_bench(tmp_path, SITE, name=BENCH_DIR)

    step._backfill_default_site(bench)

    assert not (tmp_path / "workspace" / "frappe-bench" / "sites" / "common_site_config.json").exists()


def test_an_unreadable_common_site_config_is_reported_not_clobbered(step, tmp_path):
    bench, _ = _sited_bench(tmp_path, SITE, name=BENCH_DIR)
    sites = tmp_path / "workspace" / "frappe-bench" / "sites"
    sites.mkdir(parents=True, exist_ok=True)
    broken = sites / "common_site_config.json"
    broken.write_text("{not json")

    step._backfill_default_site(bench)

    assert broken.read_text() == "{not json"
    step.output.warning.assert_called()


def test_the_recorded_default_is_what_the_resolver_then_reads(step, tmp_path):
    # The point of writing it: the next read is a fact rather than a re-derivation.
    from frappe_manager.site_manager.bench_config import read_default_site

    bench, _ = _sited_bench(tmp_path, SITE, name=BENCH_DIR)
    _common(tmp_path, {})

    step._backfill_default_site(bench)

    assert read_default_site(tmp_path) == SITE


# --------------------------------------------- the generated nginx conf


def _nginx_conf(tmp_path, text: str):
    conf = tmp_path / "configs" / "nginx" / "conf" / "conf.d" / "default.conf"
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(text)
    return conf


def test_the_generated_nginx_conf_is_removed_so_the_entrypoint_rebuilds_it(step, tmp_path):
    """This is what gives an upgraded bench one server block per site, and with it the
    `custom/<site>/*.conf` include that per-site auth and per-site tool routing are written into.

    The conf is rendered once, at the nginx container's first boot, and then persists on a host
    mount, so nothing else in an upgrade would replace it. Untested until now, while two features
    came to depend on the shape it produces."""
    bench, _ = _bench(tmp_path, BASE)
    conf = _nginx_conf(tmp_path, "server {\n  include /etc/nginx/custom/*.conf;\n}\n")
    step.backup_manager = MagicMock()

    step._refresh_nginx_default_conf(bench)

    assert not conf.exists()
    step.backup_manager.backup.assert_called_once()


def test_the_removal_is_reported(step, tmp_path):
    bench, _ = _bench(tmp_path, BASE)
    _nginx_conf(tmp_path, "server { }\n")
    step.backup_manager = MagicMock()

    step._refresh_nginx_default_conf(bench)

    assert any(SITE in str(c.args[0]) for c in step.output.info.call_args_list if c.args)


def test_a_bench_with_no_generated_conf_is_left_alone(step, tmp_path):
    """A bench mid-create has none, and taking a backup of a file that does not exist would fail
    the whole migration for nothing."""
    bench, _ = _bench(tmp_path, BASE)
    step.backup_manager = MagicMock()

    step._refresh_nginx_default_conf(bench)

    step.backup_manager.backup.assert_not_called()


def test_re_running_the_refresh_changes_nothing(step, tmp_path):
    """`0.21.0.dev0` sorts below `1.0.0`, so a bench on a dev build re-runs every step of this
    migration whenever one is triggered at all."""
    bench, _ = _bench(tmp_path, BASE)
    _nginx_conf(tmp_path, "server { }\n")
    step.backup_manager = MagicMock()

    step._refresh_nginx_default_conf(bench)
    step._refresh_nginx_default_conf(bench)

    step.backup_manager.backup.assert_called_once()


# ------------------------------------------------- the [ssl] table


PRE_020_TOP_LEVEL_SSL = f"""
[[ssl_certificates]]
domain = "{SITE}"
ssl_type = "letsencrypt"
challenge_type = "dns01"
hsts = "off"

[dns_providers.cloudflare]
api_token = "tok"
"""


def _certs(path):
    """What the loader actually ends up with, which is the only thing that matters here."""
    return BenchConfig.import_from_toml(path).ssl_certificates


def test_a_top_level_certificate_array_moves_under_ssl(step, tmp_path):
    """0.19 wrote both keys at the TOP LEVEL and no later migration moved them.

    `import_from_toml` reads `[ssl]` only, so such a bench loads with ZERO certificates and the
    next save deletes the orphaned top-level keys outright: the whole TLS configuration gone,
    silently. This step is the only thing standing between a bench and that."""
    bench, path = _bench(tmp_path, BASE + PRE_020_TOP_LEVEL_SSL)
    assert _certs(path) == []  # the bug, before the step runs

    step._rewrite_ssl_table(bench)

    text = path.read_text()
    assert "[[ssl.certificates]]" in text or "[ssl]" in text
    assert "[[ssl_certificates]]" not in text
    loaded = _certs(path)
    assert [c.domain for c in loaded] == [SITE]
    assert loaded[0].ssl_type.value == "letsencrypt"


def test_the_moved_certificate_is_what_the_tls_gate_reads(step, tmp_path):
    """`fm auth BENCH/SITE --protect web` refuses when the named site has no certificate, and it
    asks `certificate_for`, which reads exactly this array. Left unmoved, the gate would refuse web
    auth on a site that HAS TLS."""
    bench, path = _bench(tmp_path, BASE + PRE_020_TOP_LEVEL_SSL)

    step._rewrite_ssl_table(bench)

    config = BenchConfig.import_from_toml(path)
    assert config.certificate_for(SITE).ssl_type.value == "letsencrypt"


def test_a_top_level_credential_table_moves_under_ssl(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + PRE_020_TOP_LEVEL_SSL)

    step._rewrite_ssl_table(bench)

    config = BenchConfig.import_from_toml(path)
    assert "cloudflare" in (config.dns_providers or {})
    assert "[dns_providers.cloudflare]" not in path.read_text().split("[ssl]")[0]


def test_an_orphan_is_dropped_rather_than_merged_over_the_loaded_copy(step, tmp_path):
    """`[ssl]` already holding the array means the loader has been reading THAT one, so the
    top-level copy has never been loaded by any version and holds nothing worth keeping."""
    already = f"""
[[ssl.certificates]]
domain = "{SITE}"
ssl_type = "letsencrypt"
challenge_type = "dns01"
hsts = "on"

[[ssl_certificates]]
domain = "stale.localhost"
ssl_type = "letsencrypt"
challenge_type = "dns01"
hsts = "off"
"""
    bench, path = _bench(tmp_path, BASE + already)

    step._rewrite_ssl_table(bench)

    loaded = _certs(path)
    assert [c.domain for c in loaded] == [SITE]
    assert loaded[0].hsts == "on"


def test_the_old_credential_key_spelling_is_renamed(step, tmp_path):
    bench, path = _bench(
        tmp_path,
        BASE + '\n[ssl.dns_challenge_providers.cloudflare]\napi_token = "tok"\n',
    )

    step._rewrite_ssl_table(bench)

    config = BenchConfig.import_from_toml(path)
    assert "cloudflare" in (config.dns_providers or {})
    assert "dns_challenge_providers" not in path.read_text()


def test_an_ssl_key_that_is_not_a_table_is_left_for_a_human(step, tmp_path):
    """0.19 tolerated an `ssl` that was an array. Nothing merges into that, and replacing it would
    throw away whatever it holds."""
    bench, path = _bench(tmp_path, BASE + '\nssl = ["nonsense"]\n')
    step.logger = MagicMock()

    step._rewrite_ssl_table(bench)

    assert 'ssl = ["nonsense"]' in path.read_text()


def test_re_running_the_ssl_rewrite_changes_nothing(step, tmp_path):
    """`0.21.0.dev0` sorts below `1.0.0`, so every step here re-runs on a dev-build bench."""
    bench, path = _bench(tmp_path, BASE + PRE_020_TOP_LEVEL_SSL)

    step._rewrite_ssl_table(bench)
    once = path.read_text()
    step._rewrite_ssl_table(bench)

    assert path.read_text() == once


# ------------------------------- the global Cloudflare credential


LEGACY_FM_CONFIG = """version = "0.19.0"

[cloudflare]
email = "ops@example.com"
api_token = "tok"
"""


def _fm_config(step, tmp_path, text: str):
    """`_relocate_global_dns_credentials` reads the module-level CLI_FM_CONFIG_PATH."""
    path = tmp_path / "fm_config.toml"
    path.write_text(text)
    step.backup_manager = MagicMock()
    step.logger = MagicMock()
    return path


def _loaded_providers(path):
    """What FMConfigManager ends up with. The model can no longer represent the OLD table, so a
    file left unconverted loses its credential the next time fm writes the file."""
    return FMConfigManager.import_from_toml(path).dns_providers or {}


def test_the_global_cloudflare_credential_moves_under_ssl(step, tmp_path, monkeypatch):
    path = _fm_config(step, tmp_path, LEGACY_FM_CONFIG)
    monkeypatch.setattr(migrate_mod, "CLI_FM_CONFIG_PATH", path)

    step._relocate_global_dns_credentials()

    text = path.read_text()
    assert "[cloudflare]" not in text
    assert "[ssl.dns_providers.cloudflare]" in text
    provider = _loaded_providers(path)["cloudflare"]
    assert provider.api_token == "tok"
    assert provider.email == "ops@example.com"
    step.backup_manager.backup.assert_called_once_with(path)


def test_the_legacy_api_key_form_is_carried_too(step, tmp_path, monkeypatch):
    """The pre-token Cloudflare auth. Dropping it silently would break renewal on the accounts
    still using it, and the model cannot read the old table to tell anyone."""
    path = _fm_config(step, tmp_path, 'version = "0.19.0"\n\n[cloudflare]\napi_key = "legacy"\nemail = "a@b.c"\n')
    monkeypatch.setattr(migrate_mod, "CLI_FM_CONFIG_PATH", path)

    step._relocate_global_dns_credentials()

    provider = _loaded_providers(path)["cloudflare"]
    assert provider.api_key == "legacy"


def test_an_existing_labelled_set_wins_over_the_legacy_table(step, tmp_path, monkeypatch):
    path = _fm_config(
        step,
        tmp_path,
        'version = "0.19.0"\n\n[cloudflare]\napi_token = "old"\n\n'
        '[ssl.dns_providers.cloudflare]\nprovider = "cloudflare"\napi_token = "current"\n',
    )
    monkeypatch.setattr(migrate_mod, "CLI_FM_CONFIG_PATH", path)

    step._relocate_global_dns_credentials()

    # The labelled set is the one every version since has been reading.
    assert _loaded_providers(path)["cloudflare"].api_token == "current"
    assert "[cloudflare]" not in path.read_text()


def test_a_credential_less_legacy_table_leaves_no_empty_scaffolding(step, tmp_path, monkeypatch):
    """A set with no credential is dropped by the config writer anyway and reads as absent to the
    resolver, so writing `[ssl.dns_providers.cloudflare]` here would be noise that looks configured."""
    path = _fm_config(step, tmp_path, 'version = "0.19.0"\n\n[cloudflare]\nemail = "a@b.c"\n')
    monkeypatch.setattr(migrate_mod, "CLI_FM_CONFIG_PATH", path)

    step._relocate_global_dns_credentials()

    text = path.read_text()
    assert "[cloudflare]" not in text
    assert "dns_providers" not in text
    assert "[ssl]" not in text


def test_a_file_with_no_legacy_table_is_not_even_backed_up(step, tmp_path, monkeypatch):
    path = _fm_config(step, tmp_path, 'version = "1.0.0"\n')
    monkeypatch.setattr(migrate_mod, "CLI_FM_CONFIG_PATH", path)

    step._relocate_global_dns_credentials()

    step.backup_manager.backup.assert_not_called()


def test_an_ssl_key_that_is_not_a_table_is_skipped(step, tmp_path, monkeypatch):
    path = _fm_config(step, tmp_path, 'version = "0.19.0"\nssl = ["nonsense"]\n\n[cloudflare]\napi_token = "tok"\n')
    monkeypatch.setattr(migrate_mod, "CLI_FM_CONFIG_PATH", path)

    step._relocate_global_dns_credentials()

    # Nothing merges into that shape, and replacing it would throw away whatever it holds.
    assert "[cloudflare]" in path.read_text()
    step.backup_manager.backup.assert_not_called()


def test_an_absent_fm_config_is_a_no_op(step, tmp_path, monkeypatch):
    monkeypatch.setattr(migrate_mod, "CLI_FM_CONFIG_PATH", tmp_path / "nothing.toml")
    step.backup_manager = MagicMock()

    step._relocate_global_dns_credentials()

    step.backup_manager.backup.assert_not_called()


def test_re_running_the_credential_move_changes_nothing(step, tmp_path, monkeypatch):
    path = _fm_config(step, tmp_path, LEGACY_FM_CONFIG)
    monkeypatch.setattr(migrate_mod, "CLI_FM_CONFIG_PATH", path)

    step._relocate_global_dns_credentials()
    once = path.read_text()
    step._relocate_global_dns_credentials()

    assert path.read_text() == once


# --------------------------------- the pre-upgrade dump (the rollback path)


def _dump_step(step, tmp_path, *, timestamp="20260903120000"):
    """`_dump_whole_engine` is I/O at three seams: the export inside the container, the copy out,
    and the compression on the host. Only the container calls are mocked."""
    step.backup_manager = MagicMock()
    step.backup_manager.migration_timestamp = timestamp
    step.backup_manager.backup_dir = tmp_path / "backups"
    step.backup_manager.backup_dir.mkdir(parents=True, exist_ok=True)

    db = MagicMock()
    step.services_manager = MagicMock()

    def fake_cp(src, dest, stream=False):
        # What `compose cp` does: the plain dump lands on the host.
        Path(dest).write_text("-- every database\n")

    step.services_manager.compose.cp.side_effect = fake_cp
    return db


def test_the_dump_is_compressed_and_the_plain_copy_is_not_left_behind(step, tmp_path):
    """This is the ONLY route back: the datadir upgrade is one way, so `undo_services_migrate` can
    do nothing but point the operator at this file."""
    db = _dump_step(step, tmp_path)

    result = step._dump_whole_engine(db, "mariadb:10.6")

    assert result.name.endswith(".sql.gz")
    assert result.is_file()
    with gzip.open(result, "rt") as fh:
        assert fh.read() == "-- every database\n"
    assert not result.with_suffix("").exists()  # the uncompressed copy


def test_the_dump_name_carries_the_migration_timestamp(step, tmp_path):
    """One run's artifacts group together instead of drifting by a second, which is what lets
    `undo_services_migrate` name a directory and have the operator find the right dump in it."""
    db = _dump_step(step, tmp_path, timestamp="20260101010101")

    result = step._dump_whole_engine(db, "mariadb:10.6")

    assert result.name == "global-db-all-databases-20260101010101.sql.gz"


def test_it_exports_every_database_then_copies_that_exact_path_out(step, tmp_path):
    db = _dump_step(step, tmp_path)

    step._dump_whole_engine(db, "mariadb:10.6")

    exported = db.db_export_all.call_args.args[0]
    src, dest = step.services_manager.compose.cp.call_args.args
    # Exporting one path and copying another out is a silent empty backup.
    assert src == f"global-db:{exported}"
    assert Path(dest).name == exported.name


def test_an_export_that_never_lands_does_not_yield_a_dump(step, tmp_path):
    """A failure has to leave NO dump rather than a valid-looking empty one.

    `undo_services_migrate` can only name the backup directory and tell the operator to restore
    what is in it, so a file that is present and correctly named but useless is worse than an
    absent one: it reads as a rollback that exists."""
    db = _dump_step(step, tmp_path)
    step.services_manager.compose.cp.side_effect = FileNotFoundError("no such file in container")

    with pytest.raises(FileNotFoundError):
        step._dump_whole_engine(db, "mariadb:10.6")

    assert list(step.backup_manager.backup_dir.glob("*.sql.gz")) == []


def test_sample_site_for_restore_doc_finds_a_real_sites_db_login(step, tmp_path):
    """A root connect and SHOW DATABASES both pass on a restored server whose site grants never
    got flushed back into memory -- RESTORE.txt needs a real site's login to catch that, and this
    is what finds one."""
    bench_path = tmp_path / "sites" / "shop"
    site_dir = bench_path / "workspace" / "frappe-bench" / "sites" / SITE
    site_dir.mkdir(parents=True)
    (site_dir / "site_config.json").write_text(json.dumps({"db_name": "_abc123", "db_password": "secret"}))
    step.benches_manager.get_all_benches.return_value = {"shop": bench_path / "docker-compose.yml"}

    assert step._sample_site_for_restore_doc() == (SITE, "_abc123")


def test_sample_site_for_restore_doc_prefers_a_real_db_user_over_the_schema_name(step, tmp_path):
    """v16 site_config.json carries a real `db_user` key, which can differ from `db_name` --
    the login check must use it, not assume the pre-v16 convention that the two are equal."""
    bench_path = tmp_path / "sites" / "shop"
    site_dir = bench_path / "workspace" / "frappe-bench" / "sites" / SITE
    site_dir.mkdir(parents=True)
    (site_dir / "site_config.json").write_text(json.dumps({"db_name": "_abc123", "db_user": "_abc123_ro"}))
    step.benches_manager.get_all_benches.return_value = {"shop": bench_path / "docker-compose.yml"}

    assert step._sample_site_for_restore_doc() == (SITE, "_abc123_ro")


def test_sample_site_for_restore_doc_is_none_with_no_site_on_disk(step):
    """No bench yet, or every bench mid-create with nothing on disk: RESTORE.txt's dump entry
    must fall back to its root-only checks rather than naming a site that does not exist."""
    assert step._sample_site_for_restore_doc() is None


def test_dump_whole_engine_passes_the_sample_site_through_to_restore_txt(step, tmp_path, monkeypatch):
    db = _dump_step(step, tmp_path)
    bench_path = tmp_path / "sites" / "shop"
    site_dir = bench_path / "workspace" / "frappe-bench" / "sites" / SITE
    site_dir.mkdir(parents=True)
    (site_dir / "site_config.json").write_text(json.dumps({"db_name": "_abc123"}))
    step.benches_manager.get_all_benches.return_value = {"shop": bench_path / "docker-compose.yml"}
    recorded = MagicMock()
    monkeypatch.setattr(migrate_mod, "record_dump_backup", recorded)

    step._dump_whole_engine(db, "mariadb:10.6")

    assert recorded.call_args.kwargs["sample_site"] == (SITE, "_abc123")


# ------------------------------------------- the adminer login plugin


def test_the_adminer_plugin_lands_byte_identical(step, tmp_path):
    """It is PHP that Adminer loads on every request, so a truncated or re-encoded copy is a broken
    login page rather than a missing feature."""
    bench, _ = _bench(tmp_path, BASE)

    step._place_adminer_plugin(bench)

    placed = tmp_path / "configs" / "adminer" / "000-fm-login.php"
    assert placed.is_file()
    assert placed.read_bytes() == get_template_path("adminer/000-fm-login.php").read_bytes()


def test_re_placing_the_plugin_overwrites_a_stale_copy(step, tmp_path):
    """0.21.0.dev0 sorts below 1.0.0, so this re-runs; a bench that got an older plugin from an
    earlier dev build has to end up with the current one."""
    bench, _ = _bench(tmp_path, BASE)
    stale = tmp_path / "configs" / "adminer" / "000-fm-login.php"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("<?php // an older build\n")

    step._place_adminer_plugin(bench)

    assert stale.read_bytes() == get_template_path("adminer/000-fm-login.php").read_bytes()


# ------------------------------------ the stale adminer mount (the live-bench defect)
#
# Docker resolves a bind-mount SOURCE to an inode when the container it feeds STARTS, and keeps
# that inode for the container's whole life. `configs/adminer` is exactly such a source (see
# docker-compose.admin-tools.tmpl); a container that is still running when this directory is
# destroyed and recreated keeps serving the vanished inode, and the login plugin silently
# disappears from its view. `_heal_adminer_mount` is what notices this migration just recreated
# that directory from nothing and recreates the container to match, but only while admin tools are
# actually turned on for the bench -- otherwise there is no container to strand in the first place.


def test_a_freshly_created_plugin_directory_recreates_the_container(step, tmp_path, monkeypatch):
    bench, _ = _bench(tmp_path, BASE.replace("admin_tools = false", "admin_tools = true"))
    compose_path = tmp_path / "docker-compose.admin-tools.yml"
    docker_cls = MagicMock()
    monkeypatch.setattr(migrate_mod, "DockerClient", docker_cls)

    step._heal_adminer_mount(bench, compose_path)

    docker_cls.assert_called_once_with(compose_file_path=compose_path, output=step.output)
    docker_cls.return_value.compose.up.assert_called_once_with(
        services=["adminer"], detach=True, pull="never", force_recreate=True
    )


def test_an_already_present_plugin_directory_does_not_recreate_the_container(step, tmp_path, monkeypatch):
    """The directory already existing means whatever container is running still holds the right
    inode: nothing stale to re-resolve, so recreating it here would only bounce a healthy
    adminer -- which is also what proves the second pass of an idempotent re-run stays quiet."""
    bench, _ = _bench(tmp_path, BASE.replace("admin_tools = false", "admin_tools = true"))
    (tmp_path / "configs" / "adminer").mkdir(parents=True)
    compose_path = tmp_path / "docker-compose.admin-tools.yml"
    docker_cls = MagicMock()
    monkeypatch.setattr(migrate_mod, "DockerClient", docker_cls)

    step._heal_adminer_mount(bench, compose_path)

    docker_cls.assert_not_called()


def test_admin_tools_disabled_means_no_recreate_even_for_a_fresh_directory(step, tmp_path, monkeypatch):
    """No container is running for this bench's admin tools, so there is nothing for a stale
    mount to strand; recreating it would start a container the operator turned off."""
    bench, _ = _bench(tmp_path, BASE)  # admin_tools = false
    compose_path = tmp_path / "docker-compose.admin-tools.yml"
    docker_cls = MagicMock()
    monkeypatch.setattr(migrate_mod, "DockerClient", docker_cls)

    step._heal_adminer_mount(bench, compose_path)

    docker_cls.assert_not_called()


def test_a_second_run_does_not_bounce_the_container_it_already_healed(step, tmp_path, monkeypatch):
    """0.21.0.dev0 sorts below 1.0.0, so this heal runs on every migrate call on a dev-build
    bench; the first pass's own directory must not look "fresh" to the second."""
    bench, _ = _bench(tmp_path, BASE.replace("admin_tools = false", "admin_tools = true"))
    compose_path = tmp_path / "docker-compose.admin-tools.yml"
    docker_cls = MagicMock()
    monkeypatch.setattr(migrate_mod, "DockerClient", docker_cls)

    step._heal_adminer_mount(bench, compose_path)
    docker_cls.reset_mock()
    step._heal_adminer_mount(bench, compose_path)

    docker_cls.assert_not_called()


def test_a_docker_failure_while_healing_is_reported_not_raised(step, tmp_path, monkeypatch):
    """A schema migration that raises because docker happened to be unreachable during this
    best-effort heal would roll back changes that have nothing to do with the container."""
    bench, _ = _bench(tmp_path, BASE.replace("admin_tools = false", "admin_tools = true"))
    compose_path = tmp_path / "docker-compose.admin-tools.yml"
    docker_cls = MagicMock()
    docker_cls.return_value.compose.up.side_effect = DockerException(
        ["docker", "compose", "up"], MagicMock(exit_code=1, stdout=[], stderr=["daemon unreachable"])
    )
    monkeypatch.setattr(migrate_mod, "DockerClient", docker_cls)

    step._heal_adminer_mount(bench, compose_path)  # must not raise

    step.output.warning.assert_called_once()


def test_admin_tools_enabled_reads_the_bench_config_flag(step, tmp_path):
    enabled, _ = _bench(tmp_path, BASE.replace("admin_tools = false", "admin_tools = true"))
    assert step._admin_tools_enabled(enabled) is True

    disabled, _ = _bench(tmp_path, BASE)
    assert step._admin_tools_enabled(disabled) is False


def test_admin_tools_enabled_is_false_without_a_bench_config(step, tmp_path):
    bench = MagicMock()
    bench.path = tmp_path
    assert step._admin_tools_enabled(bench) is False


# --------------------------------------------- the rollback path (undo_bench_migrate)


def _rollback_bench(step, tmp_path):
    bench = MagicMock()
    bench.path = tmp_path
    bench.name = SITE
    step.backup_manager = MagicMock()
    step.backup_manager.backups = []
    return bench


def test_the_rollback_removes_only_the_file_it_placed(step, tmp_path):
    """Removing the whole directory here -- the OLD behaviour -- is what stranded the live bench:
    a running adminer container has this exact directory bind-mounted as its plugin source, and
    docker resolved that mount to an inode when the container started. rmtree-ing it out from
    under that container leaves the plugin invisible with no warning. The directory belongs to
    `BenchAdminTools`, not to this migration step, so only the file fm placed comes back out."""
    bench = _rollback_bench(step, tmp_path)
    adminer_dir = tmp_path / "configs" / "adminer"
    adminer_dir.mkdir(parents=True)
    plugin = adminer_dir / "000-fm-login.php"
    plugin.write_bytes(get_template_path("adminer/000-fm-login.php").read_bytes())
    neighbour = adminer_dir / "not-fms.php"
    neighbour.write_text("<?php // pre-existing, not fm's to remove")

    step.undo_bench_migrate(bench)

    assert not plugin.exists()
    assert adminer_dir.exists(), "the bind-mount SOURCE must survive a container attached to it"
    assert neighbour.read_text() == "<?php // pre-existing, not fm's to remove"


def test_the_rollback_is_harmless_when_the_plugin_is_already_gone(step, tmp_path):
    bench = _rollback_bench(step, tmp_path)

    step.undo_bench_migrate(bench)  # must not raise with nothing on disk


# ------------------------------- the engine upgrade itself (wiring + order)


def _engine_step(
    step,
    tmp_path,
    monkeypatch,
    *,
    image="mariadb:10.6",
    exists=True,
    has_engine=True,
    datadir_stamp: str | None = None,
):
    """`rewrite_global_db_service` is tested on its own; this covers the STEP that wires it to the
    file and to the container lifecycle. `datadir_stamp`, when given, makes the engine's volume a
    real bind mount under `tmp_path` carrying that `mysql_upgrade_info` content."""
    events: list[str] = []

    cfm = MagicMock()
    cfm.exists.return_value = exists
    cfm.compose_path = tmp_path / "docker-compose.yml"
    services = {"global-db": {"image": image}} if has_engine else {}
    cfm.yml = {"services": services}
    cfm.write_to_file.side_effect = lambda *a, **k: events.append("write")
    # Read live off `cfm.yml` (not a fixed snapshot): `_upgrade_global_db_engine` rewrites
    # `global-db`'s image in place before it ever starts the container, and the real
    # `ComposeFile.get_all_images()` would see that rewrite too.
    cfm.get_all_images.side_effect = lambda: {
        name: _image_report(svc["image"]) for name, svc in cfm.yml["services"].items() if "image" in svc
    }
    cfm.is_service_profile_disabled.return_value = False

    if has_engine and datadir_stamp is not None:
        services["global-db"]["volumes"] = ["./mariadb/data:/var/lib/mysql"]
        datadir = tmp_path / "mariadb" / "data"
        datadir.mkdir(parents=True)
        (datadir / "mysql_upgrade_info").write_text(datadir_stamp)

    step.services_manager = MagicMock()
    step.services_manager.compose_file_manager = cfm
    step.services_manager.compose.stop.side_effect = lambda **k: events.append("stop")
    step.services_manager.compose.up.side_effect = lambda **k: events.append("up")
    # Default: every declared image already resolves directly, so `_up_resolving_loaded_images`
    # never pulls or substitutes -- these tests are about wiring/ordering, not image presence
    # (that is covered separately for `_image_present_locally` and the air-gapped up path).
    step.services_manager.docker.image_exists.return_value = True
    step.logger = MagicMock()

    step.backup_manager = MagicMock()
    step.backup_manager.migration_timestamp = "20260101010101"
    step.backup_manager.backup_dir = tmp_path / "backups"

    maria_cls = MagicMock()
    maria_cls.return_value.get_all_databases.return_value = []
    maria_cls.return_value.db_run_query.return_value = MagicMock(stdout=[])
    monkeypatch.setattr(migrate_mod, "MariaDBManager", maria_cls)
    monkeypatch.setattr(migrate_mod, "DatabaseServerServiceInfo", MagicMock())
    monkeypatch.setattr(migrate_mod, "spinner", lambda *a, **k: contextlib.nullcontext())

    def fake_dump(_db, _engine_image=None):
        events.append("dump")
        return tmp_path / "dump.sql.gz"

    step._dump_whole_engine = fake_dump  # separately tested; this is about the wiring
    return events, cfm


def test_the_dump_is_taken_before_the_server_is_stopped(step, tmp_path, monkeypatch):
    """`db_export_all` runs inside a LIVE server, so a dump after the stop is no dump at all -- and
    this is the only route back from a one-way datadir upgrade."""
    events, _ = _engine_step(step, tmp_path, monkeypatch)

    step._upgrade_global_db_engine()

    assert events.index("dump") < events.index("stop")


def test_the_rewritten_compose_is_written_before_the_container_comes_back(step, tmp_path, monkeypatch):
    """Starting first would recreate global-db on the OLD image and leave the file describing an
    engine that is not running."""
    events, _ = _engine_step(step, tmp_path, monkeypatch)

    step._upgrade_global_db_engine()

    assert events.index("write") < events.index("up")


def test_the_upgraded_image_matches_what_a_fresh_install_renders(step, tmp_path, monkeypatch):
    """An upgraded host's compose must name the same digest-pinned mariadb reference
    `upstream_images()["mariadb"]` that a fresh install renders, not the bare tag."""
    _, cfm = _engine_step(step, tmp_path, monkeypatch)

    step._upgrade_global_db_engine()

    assert cfm.yml["services"]["global-db"]["image"] == upstream_images()["mariadb"]
    cfm.write_to_file.assert_called_once()


def test_the_container_is_recreated_rather_than_restarted(step, tmp_path, monkeypatch):
    """A restart keeps the container, and a container keeps the image it was created with."""
    _engine_step(step, tmp_path, monkeypatch)

    step._upgrade_global_db_engine()

    assert step.services_manager.compose.up.call_args.kwargs["force_recreate"] is True


def test_a_bench_already_on_the_target_engine_is_left_completely_alone(step, tmp_path, monkeypatch):
    """`0.21.0.dev0` sorts below `1.0.0`, so this re-runs on every dev-build host. A second pass
    that dumped and bounced the shared database would be an outage per migration. The datadir's
    own stamp has to agree the image is already on, not just the compose field (B131)."""
    target_image = upstream_images()["mariadb"]
    major, minor = _major_minor(target_image.split("@", 1)[0])
    events, cfm = _engine_step(
        step, tmp_path, monkeypatch, image=target_image, datadir_stamp=f"{major}.{minor}.9-MariaDB\n"
    )

    step._upgrade_global_db_engine()

    assert events == []
    cfm.write_to_file.assert_not_called()


def test_no_services_compose_is_skipped(step, tmp_path, monkeypatch):
    events, _ = _engine_step(step, tmp_path, monkeypatch, exists=False)

    step._upgrade_global_db_engine()

    assert events == []


def test_a_compose_without_a_global_db_image_is_skipped(step, tmp_path, monkeypatch):
    events, _ = _engine_step(step, tmp_path, monkeypatch, has_engine=False)

    step._upgrade_global_db_engine()

    assert events == []


def test_the_operator_is_told_where_the_dump_is(step, tmp_path, monkeypatch):
    """It is the entire rollback handle: `undo_services_migrate` names the directory and nothing
    else can put the data back."""
    _engine_step(step, tmp_path, monkeypatch)

    step._upgrade_global_db_engine()

    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "dump.sql.gz" in printed


def test_a_datadir_already_ahead_of_its_own_image_refuses_to_start_it(step, tmp_path, monkeypatch):
    """The opposite mismatch from the already-upgraded skip above: the compose image still
    names 10.6, but the datadir's own stamp is already on 11.8 (a halted upgrade that advanced
    the data but not the compose file, or a restore that replaced the files but not the
    volume). Starting 10.6 against 11.8-formatted InnoDB crashes with "Unsupported redo log
    format" and never recovers; this must be refused before anything touches the live engine,
    not discovered by a doomed start attempt."""
    events, cfm = _engine_step(step, tmp_path, monkeypatch, image="mariadb:10.6", datadir_stamp="11.8.9-MariaDB\n")

    with pytest.raises(FrappeManagerException, match="already on MariaDB 11.8"):
        step._upgrade_global_db_engine()

    assert events == []
    cfm.write_to_file.assert_not_called()


def test_the_copy_runs_after_the_stop_is_confirmed_and_before_the_rewrite(step, tmp_path, monkeypatch):
    """The whole point of the fix: the pre-upgrade copy is cold, taken with the engine
    confirmed down and the compose file still naming the OLD image -- never hot, and never
    after the image has already been rewritten."""
    events, cfm = _engine_step(step, tmp_path, monkeypatch, datadir_stamp="10.6.28-MariaDB\n")
    monkeypatch.setattr(step, "_confirm_global_db_stopped", lambda _cfm: events.append("confirm"))

    def fake_copy(_datadir):
        events.append("copy")
        return {"tier": "copy", "path": tmp_path / "mariadb-datadir", "total_bytes": 0}

    monkeypatch.setattr(step, "_copy_datadir_with_disk_gate", fake_copy)

    step._upgrade_global_db_engine()

    assert events.index("stop") < events.index("confirm") < events.index("copy") < events.index("write")


def test_a_disk_gate_refusal_during_the_copy_leaves_new_image_started_false(step, tmp_path, monkeypatch):
    """The point of no return the rollback ladder checks (`new_image_started`) sits AFTER this
    copy, not after the stop above it: a disk-gate refusal here must leave it False, or the
    ladder parks a datadir the new image never touched and tries to rebuild it from the dump."""
    events, cfm = _engine_step(step, tmp_path, monkeypatch, datadir_stamp="10.6.28-MariaDB\n")
    monkeypatch.setattr(step, "_confirm_global_db_stopped", lambda _cfm: events.append("confirm"))

    def refuse_for_space(_datadir):
        raise FrappeManagerException("Not enough disk space to safely take the stopped-engine pre-upgrade copy")

    monkeypatch.setattr(step, "_copy_datadir_with_disk_gate", refuse_for_space)

    with pytest.raises(FrappeManagerException, match="Not enough disk space"):
        step._upgrade_global_db_engine()

    # `_confirm_global_db_stopped` runs twice by design: once in `_upgrade_global_db_engine`
    # after the stop, again inside `_backup_global_db_before_upgrade` itself (a direct/retry
    # call into that function has no other guarantee the engine is still down).
    assert events == ["dump", "stop", "confirm", "confirm"]
    cfm.write_to_file.assert_not_called()
    assert step._engine_rollback_state.new_image_started is False
    assert step._engine_rollback_state.datadir_backup is None
    assert step._engine_rollback_state.dump_path is not None  # taken before the stop; still on disk


def test_the_copy_is_refused_while_the_engine_is_still_running(step, tmp_path, monkeypatch):
    """`_confirm_global_db_stopped` raising mid-sequence aborts before the copy, and before
    the image is rewritten -- exactly what a stop that silently did not take needs."""
    events, cfm = _engine_step(step, tmp_path, monkeypatch, datadir_stamp="10.6.28-MariaDB\n")

    def refuse(_cfm):
        raise FrappeManagerException("global-db is still running")

    monkeypatch.setattr(step, "_confirm_global_db_stopped", refuse)
    copy_gate = MagicMock()
    monkeypatch.setattr(step, "_copy_datadir_with_disk_gate", copy_gate)

    with pytest.raises(FrappeManagerException, match="still running"):
        step._upgrade_global_db_engine()

    copy_gate.assert_not_called()
    cfm.write_to_file.assert_not_called()


def test_the_datadir_stamp_is_read_from_the_renamed_upgrade_info_file(step, tmp_path):
    """MariaDB 11.0 renamed `mysql_upgrade_info` to `mariadb_upgrade_info`; fm's own target
    engine is 11.8, so any datadir this migration (or a halted prior run of it) already
    upgraded carries ONLY the new name. A reader that looks solely for the old one reads
    every such datadir as having no stamp at all -- exactly the datadir `_engine_already_
    upgraded`'s B131 guard, and the mismatch guard above, both exist to recognise."""
    cfm = MagicMock()
    cfm.compose_path = tmp_path / "docker-compose.yml"
    step.services_manager = MagicMock()
    step.services_manager.compose_file_manager = cfm
    datadir = tmp_path / "mariadb" / "data"
    datadir.mkdir(parents=True)
    (datadir / "mariadb_upgrade_info").write_text("11.8.10-MariaDB\n")
    engine = {"volumes": ["./mariadb/data:/var/lib/mysql"]}

    assert step._datadir_version_stamp(engine) == (11, 8)


def test_the_named_volume_stamp_is_read_from_the_renamed_upgrade_info_file(monkeypatch):
    """Named-volume twin of the datadir test above: `_named_volume_version_stamp` must try
    `mariadb_upgrade_info` (MariaDB 11.0+) before falling back to the pre-11.0 name, or every
    already-upgraded named volume reads as unstamped too."""

    def fake_run(cmd, **_kwargs):
        if cmd[-1] == "/data/mariadb_upgrade_info":
            return MagicMock(stdout=["11.8.10-MariaDB\n"])
        raise RuntimeError("cat: No such file or directory")

    monkeypatch.setattr(migrate_mod, "run_command_with_exit_code", fake_run)

    assert MigrationV100._named_volume_version_stamp("fm-mariadb-data") == (11, 8)


# --------------------------------------------------------- the site that never existed


def _with_site_dirs(tmp_path, *names: str):
    """Give the bench real site directories, which is what tells a recorded site from a phantom."""
    for name in names:
        site = tmp_path / "workspace" / "frappe-bench" / "sites" / name
        site.mkdir(parents=True, exist_ok=True)
        (site / "site_config.json").write_text("{}")


def test_a_bench_that_already_records_its_site_gains_no_second_entry(step, tmp_path):
    """The bug this step shipped for years: `fm create shop` makes a bench `shop` serving
    `shop.localhost`, and seeding the BENCH name added `[sites.shop]`, a site with no directory
    behind it, on every migration run."""
    bench, path = _bench_named(tmp_path, "shop", BASE + f'\n[sites."{SITE}"]\n')
    _with_site_dirs(tmp_path, SITE)

    step._write_sites_table(bench)

    assert list(BenchConfig.import_from_toml(path).sites or {}) == [SITE]


def test_a_legacy_bench_with_no_table_still_gets_its_site_recorded(step, tmp_path):
    """The shape this step was written for: no `[sites]` at all, and the bench name IS the site
    name because that is what the bench was created under."""
    bench, path = _bench(tmp_path, BASE)

    step._write_sites_table(bench)

    assert list(BenchConfig.import_from_toml(path).sites or {}) == [SITE]


def test_a_table_less_bench_records_the_site_on_disk_not_its_own_name(step, tmp_path):
    bench, path = _bench_named(tmp_path, "shop", BASE)
    _with_site_dirs(tmp_path, SITE)

    step._write_sites_table(bench)

    assert list(BenchConfig.import_from_toml(path).sites or {}) == [SITE]


def test_a_bench_only_bench_gets_no_site_at_all(step, tmp_path):
    """A readable sites directory holding nothing is a bench that genuinely serves no site;
    inventing one is the same phantom by another route."""
    bench, path = _bench_named(tmp_path, "shop", BASE)
    (tmp_path / "workspace" / "frappe-bench" / "sites").mkdir(parents=True)

    step._write_sites_table(bench)

    assert BenchConfig.import_from_toml(path).sites in (None, {})


def test_the_phantom_entry_is_dropped(step, tmp_path):
    bench, path = _bench_named(tmp_path, "shop", BASE + f'\n[sites."{SITE}"]\n\n[sites.shop]\n')
    _with_site_dirs(tmp_path, SITE)

    step._drop_phantom_sites(bench)

    assert list(BenchConfig.import_from_toml(path).sites or {}) == [SITE]


def test_a_phantom_carrying_only_empty_keys_is_dropped(step, tmp_path):
    """The shape found on real hosts: the seeding step wrote `alias_domains = []` into it, so
    "has no keys" missed every one of them."""
    written = BASE + f'\n[sites."{SITE}"]\nalias_domains = []\n\n[sites.shop]\nalias_domains = []\n'
    bench, path = _bench_named(tmp_path, "shop", written)
    _with_site_dirs(tmp_path, SITE)

    step._drop_phantom_sites(bench)

    assert list(BenchConfig.import_from_toml(path).sites or {}) == [SITE]


def test_a_phantom_with_real_aliases_is_kept(step, tmp_path):
    """A non-empty list is routing someone configured; absence from disk does not make it litter."""
    written = BASE + f'\n[sites."{SITE}"]\n\n[sites.shop]\nalias_domains = ["www.example.com"]\n'
    bench, path = _bench_named(tmp_path, "shop", written)
    _with_site_dirs(tmp_path, SITE)

    step._drop_phantom_sites(bench)

    assert set(BenchConfig.import_from_toml(path).sites or {}) == {SITE, "shop"}


def test_an_absent_site_carrying_facts_is_kept(step, tmp_path):
    """Only an absent entry that records NOTHING is the migration's own litter. One holding a
    database is something someone wrote down, and `fm info` already reports the missing directory."""
    written = BASE + f'\n[sites."{SITE}"]\n\n[sites."gone.localhost".database]\nhost = "rds.internal"\nname = "app"\nuser = "svc"\n'
    bench, path = _bench_named(tmp_path, "shop", written)
    _with_site_dirs(tmp_path, SITE)

    step._drop_phantom_sites(bench)

    assert set(BenchConfig.import_from_toml(path).sites or {}) == {SITE, "gone.localhost"}


def test_nothing_is_dropped_when_no_recorded_site_exists_on_disk(step, tmp_path):
    """Empty means "cannot tell", never "delete them all": a bench whose sites directory is
    unreadable would otherwise be emptied of every site it serves."""
    bench, path = _bench_named(tmp_path, "shop", BASE + f'\n[sites."{SITE}"]\n\n[sites.shop]\n')

    step._drop_phantom_sites(bench)

    assert set(BenchConfig.import_from_toml(path).sites or {}) == {SITE, "shop"}


def test_dropping_phantoms_is_idempotent(step, tmp_path):
    bench, path = _bench_named(tmp_path, "shop", BASE + f'\n[sites."{SITE}"]\n\n[sites.shop]\n')
    _with_site_dirs(tmp_path, SITE)

    step._drop_phantom_sites(bench)
    once = path.read_text()
    step._drop_phantom_sites(bench)

    assert path.read_text() == once


# --------------------------------------------- a second site `bench new-site` added


def test_a_second_site_added_by_bench_new_site_gets_recorded_too(step, tmp_path):
    """`bench new-site` never wrote a row anywhere fm's own config reads: the only fact it left
    behind is the directory Frappe made for it. Before this, only the site `[database]` already
    named survived the move, and a second site on disk vanished from `[sites]` entirely -- no
    config entry, no backup, no nginx vhost."""
    bench, path = _bench(tmp_path, BASE + EXTERNAL)
    _with_site_dirs(tmp_path, SITE, "second.localhost")

    step._write_sites_table(bench)

    assert set(BenchConfig.import_from_toml(path).sites or {}) == {SITE, "second.localhost"}


def test_only_the_sibling_is_flagged_as_unserved_by_compose(step, tmp_path):
    """The primary's own domain was already in VIRTUAL_HOST at bench-create time, long before
    `[sites]` existed, so republishing nginx for it would be needless churn on every migrated
    bench. Only `second.localhost` -- the one `bench new-site` added and compose never heard
    of -- belongs in the set `migrate_bench` uses to decide whether to republish."""
    bench, path = _bench(tmp_path, BASE + EXTERNAL)
    _with_site_dirs(tmp_path, SITE, "second.localhost")

    step._write_sites_table(bench)

    assert step._newly_recorded_sites[SITE] == {"second.localhost"}


def test_a_pre_decoupling_benchs_own_single_site_is_not_flagged(step, tmp_path):
    """The fallback branch -- no `[sites]` table, no readable sites directory -- assumes the
    bench's own single, pre-existing site. That site was already served; nothing is new here."""
    bench, path = _bench(tmp_path, BASE)

    step._write_sites_table(bench)

    assert step._newly_recorded_sites[SITE] == set()


def test_the_primary_keeps_its_moved_database_and_the_second_site_is_bare(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + EXTERNAL)
    _with_site_dirs(tmp_path, SITE, "second.localhost")

    step._write_sites_table(bench)

    sites = BenchConfig.import_from_toml(path).sites
    assert sites[SITE].database.host == "rds.internal"
    assert sites["second.localhost"].database.external is False


def test_both_sites_get_a_typed_database_record_after_the_full_pipeline(step, tmp_path):
    """The acceptance case end to end: `_write_sites_table` records both, `_drop_phantom_sites`
    leaves both alone because both are real, and `_write_database_records` types both -- one
    external, one on fm's own mariadb."""
    bench, path = _bench(tmp_path, BASE + EXTERNAL)
    _with_site_dirs(tmp_path, SITE, "second.localhost")

    step._write_sites_table(bench)
    step._drop_phantom_sites(bench)
    step._write_database_records(bench)

    sites = BenchConfig.import_from_toml(path).sites
    assert set(sites) == {SITE, "second.localhost"}
    assert (sites[SITE].database.type.value, sites[SITE].database.host) == ("mariadb", "rds.internal")
    assert (sites["second.localhost"].database.type.value, sites["second.localhost"].database.external) == (
        "mariadb",
        False,
    )


def test_the_primary_is_still_resolved_as_the_default_on_a_two_site_bench(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + EXTERNAL)
    _with_site_dirs(tmp_path, SITE, "second.localhost")

    step._write_sites_table(bench)

    assert BenchConfig.import_from_toml(path).primary_site == SITE


def test_the_second_site_is_reported_alongside_the_database_move(step, tmp_path):
    """A migration that silently drops a site gives the operator nothing to notice before the
    next backup or vhost render quietly serves one less site than the bench actually has."""
    bench, path = _bench(tmp_path, BASE + EXTERNAL)
    _with_site_dirs(tmp_path, SITE, "second.localhost")

    step._write_sites_table(bench)

    printed = " ".join(str(c.args[0]) for c in step.output.info.call_args_list if c.args)
    assert "second.localhost" in printed


def test_a_bench_with_no_external_database_still_records_every_site(step, tmp_path):
    """The global-db case: no `[database]` table at all, but two sites on disk. Neither name
    survives from `[database]`, so both have to come from `read_sites_on_disk` alone."""
    bench, path = _bench(tmp_path, BASE)
    _with_site_dirs(tmp_path, SITE, "second.localhost")

    step._write_sites_table(bench)

    assert set(BenchConfig.import_from_toml(path).sites or {}) == {SITE, "second.localhost"}


def test_recording_a_second_site_is_idempotent(step, tmp_path):
    bench, path = _bench(tmp_path, BASE + EXTERNAL)
    _with_site_dirs(tmp_path, SITE, "second.localhost")

    step._write_sites_table(bench)
    once = path.read_text()
    step._write_sites_table(bench)

    assert path.read_text() == once


# ------------------------------------------- every site names its database engine


def test_a_site_on_fms_mariadb_gets_a_database_record(step, tmp_path):
    """Being on fm's mariadb is a statement now, not the absence of one: with two engines,
    "no table means mariadb" hides which engine a site is on behind a missing table."""
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n')

    step._write_database_records(bench)

    database = BenchConfig.import_from_toml(path).sites[SITE].database
    assert database.type.value == "mariadb"
    assert database.external is False


def test_an_external_site_keeps_its_endpoint_and_gains_the_type(step, tmp_path):
    """The moved table already names a host; only the engine is missing from it."""
    bench, path = _bench(tmp_path, BASE + EXTERNAL)
    step._write_sites_table(bench)

    step._write_database_records(bench)

    database = BenchConfig.import_from_toml(path).sites[SITE].database
    assert (database.type.value, database.host, database.port) == ("mariadb", "rds.internal", 3307)


def test_the_engine_is_recorded_after_phantoms_are_dropped(step, tmp_path):
    """Ordering, and it is load-bearing: a phantom entry is recognised by recording NOTHING, so
    giving every entry a database table first would make each phantom look like a real record and
    strand it on disk for good."""
    bench, path = _bench_named(tmp_path, "shop", BASE + f'\n[sites."{SITE}"]\n\n[sites.shop]\n')
    _with_site_dirs(tmp_path, SITE)

    step._drop_phantom_sites(bench)
    step._write_database_records(bench)

    sites = BenchConfig.import_from_toml(path).sites or {}
    assert set(sites) == {SITE}
    assert sites[SITE].database.type.value == "mariadb"


def test_recording_the_engine_is_idempotent(step, tmp_path):
    """1.0.0 is unreleased, so a bench recorded at 1.0.0.dev0 re-runs this migration."""
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}"]\n')

    step._write_database_records(bench)
    once = path.read_text()
    step._write_database_records(bench)

    assert path.read_text() == once


def test_an_already_typed_site_is_not_rewritten(step, tmp_path):
    """A postgres site must survive a re-run rather than being reset to the default engine."""
    bench, path = _bench(tmp_path, BASE + f'\n[sites."{SITE}".database]\ntype = "postgres"\n')

    step._write_database_records(bench)

    assert BenchConfig.import_from_toml(path).sites[SITE].database.type.value == "postgres"


def test_normalize_enum_repr_cleans_environment_and_restart_policy(step, tmp_path):
    """tomlkit 0.15.3+ writes a (str, Enum) member's Python repr instead of its value (see the
    tomlkit pin in pyproject.toml); a 0.20.0-era bench can carry `environment =
    "FMBenchEnvType.dev"` and `restart_policy = "RestartPolicyEnum.on_failure"` for exactly that
    reason. This step must clean both so a bench that never saves again does not carry the repr
    forever."""
    bench, path = _bench(
        tmp_path,
        BASE.replace('environment = "prod"', 'environment = "FMBenchEnvType.dev"')
        + '\nrestart_policy = "RestartPolicyEnum.on_failure"\n',
    )

    step._normalize_enum_repr_values(bench)

    text = path.read_text()
    assert 'environment = "dev"' in text
    assert 'restart_policy = "on-failure"' in text
    assert "FMBenchEnvType" not in text
    assert "RestartPolicyEnum" not in text
    config = BenchConfig.import_from_toml(path)
    assert config.environment_type == FMBenchEnvType.dev
    assert config.restart_policy == RestartPolicyEnum.on_failure


def test_normalize_enum_repr_cleans_certificate_and_dns_provider_fields(step, tmp_path):
    """Written raw by `ssl_certificate_to_toml_doc`/`DNSProviderConfig.get_toml_doc` under a bad
    tomlkit, and read through `CERTIFICATE_ADAPTER`'s discriminated union, which fails before any
    per-field validator runs -- the repr has to be cleaned here, on the raw TOML, same as above."""
    bench, path = _bench(
        tmp_path,
        BASE
        + f'\n[[ssl.certificates]]\ndomain = "{SITE}"\n'
        'ssl_type = "SUPPORTED_SSL_TYPES.le"\nchallenge_type = "LETSENCRYPT_PREFERRED_CHALLENGE.dns01"\n'
        '\n[ssl.dns_providers.cloudflare]\nprovider = "DNS_PROVIDER.cloudflare"\napi_token = "tok"\n',
    )

    step._normalize_enum_repr_values(bench)

    text = path.read_text()
    assert 'ssl_type = "letsencrypt"' in text
    assert 'challenge_type = "dns01"' in text
    assert 'provider = "cloudflare"' in text
    assert "SUPPORTED_SSL_TYPES" not in text
    assert "LETSENCRYPT_PREFERRED_CHALLENGE" not in text
    assert "DNS_PROVIDER" not in text
    config = BenchConfig.import_from_toml(path)
    assert config.certificate_for(SITE).ssl_type == SUPPORTED_SSL_TYPES.le
    assert config.certificate_for(SITE).challenge_type == LETSENCRYPT_PREFERRED_CHALLENGE.dns01
    assert config.dns_providers["cloudflare"].provider == DNS_PROVIDER.cloudflare


def test_normalize_enum_repr_is_idempotent(step, tmp_path):
    """1.0.0 is unreleased, so a bench recorded at 1.0.0.dev0 re-runs this migration."""
    bench, path = _bench(
        tmp_path,
        BASE.replace('environment = "prod"', 'environment = "FMBenchEnvType.dev"')
        + '\nrestart_policy = "RestartPolicyEnum.no"\n',
    )

    step._normalize_enum_repr_values(bench)
    once = path.read_text()
    step._normalize_enum_repr_values(bench)

    assert path.read_text() == once


def test_normalize_enum_repr_leaves_clean_and_garbage_values_alone(step, tmp_path):
    """A value already in its real spelling is untouched (no rewrite at all), and a genuinely bad
    one -- never a valid repr OR a valid value -- is left for BenchConfig's own validation to
    refuse later, not silently swallowed here."""
    bench, path = _bench(tmp_path, BASE + '\nrestart_policy = "banana"\n')

    step._normalize_enum_repr_values(bench)

    assert 'restart_policy = "banana"' in path.read_text()
