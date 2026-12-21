"""The release stamp has to work on the changelog THIS repo actually ships.

It is run once, by the release workflow, on the day of a release; a mismatch between what it
looks for and what the file says is invisible until that moment and stops the release at its
first step. That is what happened: the heading carries a docs anchor and the stamper matched
the bare text.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / "scripts"))

import changelog_release

CHANGELOG = Path(__file__).parent.parent.parent.parent / "docs" / "changelog.mdx"


def test_it_stamps_the_changelog_this_repo_ships():
    """Not a fixture: the committed file is the one the release runs against."""
    text = CHANGELOG.read_text()

    # A release branch is the one place an empty Unreleased is CORRECT: release-prepare has just
    # moved every entry under the new version heading. Demanding a stampable file there fails the
    # release PR for doing exactly what it was asked to do, which is how this test took down the
    # 1.0.0 release PR. On develop, where every commit lands, Unreleased always has entries.
    unreleased = text.split("## Unreleased", 1)[-1].split("\n## ", 1)[0]
    if "\n- **" not in unreleased:
        pytest.skip("Unreleased is empty: this is a release branch, already stamped")

    stamped = changelog_release.stamp(text, "1.0.0", "2026-12-10")

    assert "## v1.0.0 - 2026-12-10" in stamped
    assert stamped.count("\n- **") == text.count("\n- **")


def test_the_anchor_on_the_heading_is_kept():
    """The anchor is what the docs site links to; a stamp that drops it breaks every
    deep link to the section."""
    text = "## Unreleased [#unreleased]\n\n- **cli:** something\n"

    stamped = changelog_release.stamp(text, "2.0.0", "2026-01-01")

    assert stamped.startswith("## Unreleased [#unreleased]\n")
    assert "## v2.0.0 - 2026-01-01" in stamped


def test_a_heading_without_an_anchor_still_works():
    text = "## Unreleased\n\n- **cli:** something\n"

    assert "## v2.0.0 - 2026-01-01" in changelog_release.stamp(text, "2.0.0", "2026-01-01")


def test_an_empty_unreleased_section_refuses():
    """A release whose notes are a bare heading is the failure this script exists to prevent."""
    with pytest.raises(SystemExit):
        changelog_release.stamp("## Unreleased [#unreleased]\n\n## v0.20.0 - 2026-01-01\n", "1.0.0", "x")


def test_entries_move_under_the_new_version_not_above_it():
    text = "## Unreleased [#unreleased]\n\n- **cli:** something\n\n## v0.20.0 - 2026-01-01\n"

    stamped = changelog_release.stamp(text, "1.0.0", "2026-12-10")

    assert stamped.index("## v1.0.0") < stamped.index("- **cli:** something")
    assert stamped.index("- **cli:** something") < stamped.index("## v0.20.0")
