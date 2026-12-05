"""Guards the exact defect that broke M18 live: `fmx migrate all --rerun` against a bench on
fm's own postgres died with `DatabaseServiceDBExportFailed`, and underneath that,
`pg_dump: error: aborting because of server version mismatch` -- the bench image's pg_dump was
pinned to PGDG major 17 while `compose.images.yml` pins fm's OWN bundled postgres server to
major 18 (`postgres:18@sha256:...`). `pg_dump` refuses outright whenever its own major trails
the server's; `psql` does not, so nothing caught this until a per-site backup actually ran.

The Dockerfile comment at the client's install line already states the intended invariant --
the client has to LEAD every server it might face, never trail one -- so this test reads both
sides and holds it, rather than re-asserting one hardcoded major that drifts the moment either
file is bumped on its own.
"""

import re
from pathlib import Path

from frappe_manager.utils.helpers import ImageRef, upstream_images

REPO_ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = REPO_ROOT / "Docker" / "frappe" / "Dockerfile"


def _bundled_postgres_major() -> int:
    """The major fm's own `postgres` compose service is pinned to, read the same way
    `check_postgres_datadir_major` reads it: through `ImageRef`, not a naive split, since the
    pin is digest-qualified (`postgres:18@sha256:...`) and a digest trails the tag."""
    ref = ImageRef.parse(upstream_images()["postgres"])
    assert ref.tag, "compose.images.yml's postgres pin lost its tag"
    return int(ref.tag.split(".", 1)[0])


def _bench_client_major() -> int:
    """The PGDG `postgresql-client-N` package major the bench image installs."""
    match = re.search(r"\bpostgresql-client-(\d+)\b", DOCKERFILE.read_text())
    assert match, "Docker/frappe/Dockerfile no longer pins a postgresql-client-N package"
    return int(match.group(1))


def test_bench_pg_dump_does_not_trail_fms_own_bundled_postgres():
    # Equal is the floor, not just "close enough": pg_dump refuses on ANY server major newer
    # than its own, so a client behind by even one major cannot back up fm's own server, let
    # alone lead the external ones the Dockerfile's comment also promises to cover.
    assert _bench_client_major() >= _bundled_postgres_major()
