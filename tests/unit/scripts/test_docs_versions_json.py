"""The docs site's version list is merged by a node snippet inside docs-next.yml.

It runs once per publish, on a file that lives on gh-pages and nowhere else, so a mistake in it
is invisible until a reader opens the site and sees the wrong version. The snippet is extracted
from the workflow and run for real here rather than reimplemented, so these tests fail if the
workflow's own copy changes.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).parent.parent.parent.parent / ".github" / "workflows" / "docs-next.yml"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is how the workflow runs it")


def _snippet() -> str:
    body = WORKFLOW.read_text().split("node - <<'JS'\n")[1].split("\n          JS")[0]
    return "\n".join(line[10:] for line in body.split("\n"))


def _merge(current: list[dict], *, mode: str, slug: str, full: str, tmp_path: Path) -> list[dict]:
    (tmp_path / "current-versions.json").write_text(json.dumps(current))
    out_dir = tmp_path / "root-publish"
    out_dir.mkdir(exist_ok=True)
    source = _snippet().replace("/tmp/current-versions.json", str(tmp_path / "current-versions.json"))
    source = source.replace("/tmp/root-publish", str(out_dir))
    # node, with the workflow's own snippet: reimplementing the merge here would test this
    # file instead of the thing that runs on a publish.
    subprocess.run(  # noqa: S603
        [shutil.which("node") or "node", "-e", source],
        env={**os.environ, "SLUG": slug, "FULL": full, "MODE": mode},
        check=True,
    )
    return json.loads((out_dir / "versions.json").read_text())


def test_a_stale_entry_claiming_this_slug_as_an_alias_is_dropped(tmp_path):
    """mike published a dev build under its full VERSION with a `dev` alias, so rtCamp's list
    held {version: 0.20.0.dev0, aliases: [dev]}. Writing our {version: dev} entry beside it left
    two records answering to `dev`, and the switcher showed the stale title on a site that had
    just published a newer one."""
    current = [
        {"version": "0.20.0.dev0", "title": "0.20.0.dev0", "aliases": ["dev"]},
        {"version": "v0.20", "title": "v0.20", "aliases": ["latest"]},
    ]

    merged = _merge(current, mode="dev", slug="dev", full="1.0.0.dev0", tmp_path=tmp_path)

    assert [v["version"] for v in merged] == ["v0.20", "dev"]
    assert next(v for v in merged if v["version"] == "dev")["title"] == "1.0.0.dev0"


def test_a_release_keeps_entries_that_do_not_claim_its_slug(tmp_path):
    """The sweep is narrow on purpose: only a record claiming THIS publish's name goes."""
    current = [
        {"version": "dev", "title": "1.0.0.dev0", "aliases": []},
        {"version": "v0.20", "title": "v0.20", "aliases": ["latest"]},
    ]

    merged = _merge(current, mode="release", slug="v1.0.0", full="1.0.0", tmp_path=tmp_path)

    assert {v["version"] for v in merged} == {"dev", "v0.20", "v1.0.0"}


def test_a_release_takes_latest_off_whatever_held_it(tmp_path):
    current = [{"version": "v0.20", "title": "v0.20", "aliases": ["latest"]}]

    merged = _merge(current, mode="release", slug="v1.0.0", full="1.0.0", tmp_path=tmp_path)

    assert [v["aliases"] for v in merged if v["version"] == "v0.20"] == [[]]
    assert [v["aliases"] for v in merged if v["version"] == "v1.0.0"] == [["latest"]]


def test_republishing_the_same_slug_replaces_rather_than_duplicates(tmp_path):
    current = [{"version": "dev", "title": "0.9.0.dev0", "aliases": []}]

    merged = _merge(current, mode="dev", slug="dev", full="1.0.0.dev0", tmp_path=tmp_path)

    assert merged == [{"version": "dev", "title": "1.0.0.dev0", "aliases": []}]


def test_a_manual_rehearsal_is_titled_by_its_slug_and_takes_no_alias(tmp_path):
    """A dispatch publishes a rehearsal directory that must never become `latest` or pretend to
    be the version it was built from."""
    current = [{"version": "v0.20", "title": "v0.20", "aliases": ["latest"]}]

    merged = _merge(current, mode="manual", slug="preview", full="1.0.0", tmp_path=tmp_path)

    preview = next(v for v in merged if v["version"] == "preview")
    assert preview["title"] == "preview"
    assert preview["aliases"] == []
    assert next(v for v in merged if v["version"] == "v0.20")["aliases"] == ["latest"]
