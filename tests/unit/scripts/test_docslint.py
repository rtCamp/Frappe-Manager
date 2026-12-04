"""Contract for scripts/docslint.py, the docs CI gate.

A lint that cannot fail is worse than no lint, because it is trusted. These tests exist
because the realistic way this script breaks is not a crash: it is someone simplifying a
check until it silently passes everything. Each test below injects the defect the check is
supposed to catch, so neutering a check turns a test red instead of turning CI green.

The dash check earned its test the hard way. It originally fired on
`fm shell mybench -- bench build`, a POSIX argument separator inside a shell example, and
the fix (skip fenced code) is one `continue` away from ignoring the whole file.
"""

import importlib.util
import json
import typing
from pathlib import Path

import pytest
from pydantic import BaseModel

SCRIPT = Path(__file__).parent.parent.parent.parent / "scripts" / "docslint.py"


@pytest.fixture
def dl():
    """The script, loaded as a module. It is a script, not a package, so no import path."""
    spec = importlib.util.spec_from_file_location("docslint_under_test", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _doc(tmp_path: Path, body: str) -> list[Path]:
    f = tmp_path / "page.md"
    f.write_text(body)
    return [f]


class TestDashStyle:
    def test_an_em_dash_in_prose_is_caught(self, dl, tmp_path):
        assert dl.check_dashes(_doc(tmp_path, "A sentence \u2014 like this.\n"))

    def test_an_en_dash_in_prose_is_caught(self, dl, tmp_path):
        assert dl.check_dashes(_doc(tmp_path, "Ports 80\u201390 are used.\n"))

    def test_a_prose_double_dash_connector_is_caught(self, dl, tmp_path):
        assert dl.check_dashes(_doc(tmp_path, "The bench restarts -- and then resumes.\n"))

    def test_a_dash_inside_a_fenced_block_is_left_alone(self, dl, tmp_path):
        """`--` in a shell example is an argument separator, not prose style."""
        body = "Prose is fine.\n\n```bash\nfm shell mybench -- bench build\n```\n"

        assert dl.check_dashes(_doc(tmp_path, body)) == []

    def test_an_em_dash_inside_a_fence_is_also_left_alone(self, dl, tmp_path):
        assert dl.check_dashes(_doc(tmp_path, "```\necho a \u2014 b\n```\n")) == []

    def test_prose_after_a_closed_fence_is_checked_again(self, dl, tmp_path):
        """The fence flag has to toggle off, or one code block disables the rest of the file."""
        body = "```bash\nfm restart -- x\n```\n\nThen a real \u2014 dash in prose.\n"

        assert dl.check_dashes(_doc(tmp_path, body))

    def test_a_real_flag_is_not_mistaken_for_a_prose_dash(self, dl, tmp_path):
        assert dl.check_dashes(_doc(tmp_path, "Pass --no-drain to interrupt the job.\n")) == []


class TestMdxHazards:
    """Four prose shapes that mkdocs/zensical ignore today and MDX will not compile: a raw
    `<` or `{`, a CommonMark autolink, and an unrecognised fence language.
    """

    def test_a_placeholder_like_bench_is_caught(self, dl, tmp_path):
        assert dl.check_mdx_hazards(_doc(tmp_path, "Set it to <bench> and restart.\n"))

    def test_a_paired_placeholder_pattern_is_caught(self, dl, tmp_path):
        assert dl.check_mdx_hazards(_doc(tmp_path, "The container is named fm__<bench>__nginx.\n"))

    def test_a_two_placeholder_tag_is_caught(self, dl, tmp_path):
        assert dl.check_mdx_hazards(_doc(tmp_path, "The image is built as <repo>-nginx:<tag> today.\n"))

    def test_an_unpaired_less_than_is_caught(self, dl, tmp_path):
        """`<3.14`: no closing `>` at all, still read as the start of JSX."""
        assert dl.check_mdx_hazards(_doc(tmp_path, "Works on any version <3.14.\n"))

    def test_a_shell_style_brace_expansion_is_caught(self, dl, tmp_path):
        assert dl.check_mdx_hazards(_doc(tmp_path, "Set base_image to ${FM_ACTION_BASE_TAG} first.\n"))

    def test_an_attribute_list_brace_is_caught(self, dl, tmp_path):
        assert dl.check_mdx_hazards(_doc(tmp_path, "- :material-cog:{ .lg .middle } **Settings**\n"))

    def test_a_heading_anchor_gets_its_own_targeted_message(self, dl, tmp_path):
        hits = dl.check_mdx_hazards(_doc(tmp_path, "## The scheduler {#the-scheduler}\n"))

        assert hits
        assert "[#id]" in hits[0]

    def test_a_commonmark_autolink_is_caught(self, dl, tmp_path):
        hits = dl.check_mdx_hazards(_doc(tmp_path, "Go to <https://example.com/tokens> first.\n"))

        assert hits
        assert "[text](https://example.com/tokens)" in hits[0]

    def test_an_autolink_is_not_also_reported_as_a_raw_less_than(self, dl, tmp_path):
        hits = dl.check_mdx_hazards(_doc(tmp_path, "Go to <https://example.com/tokens> first.\n"))

        assert len(hits) == 1

    def test_an_unknown_fence_language_is_caught(self, dl, tmp_path):
        hits = dl.check_mdx_hazards(_doc(tmp_path, "```tree\nroot/\n  child/\n```\n"))

        assert hits
        assert "tree" in hits[0]

    def test_a_known_fence_language_is_left_alone(self, dl, tmp_path):
        assert dl.check_mdx_hazards(_doc(tmp_path, "```bash\necho <bench>\n```\n")) == []

    def test_a_fence_with_no_language_is_left_alone(self, dl, tmp_path):
        assert dl.check_mdx_hazards(_doc(tmp_path, "```\necho hi\n```\n")) == []

    def test_a_backtick_span_protects_every_class(self, dl, tmp_path):
        body = (
            "Use `<bench>`, `${FM_ACTION_BASE_TAG}` and `<https://example.com>` in your "
            "command, same as `{ .lg .middle }`.\n"
        )

        assert dl.check_mdx_hazards(_doc(tmp_path, body)) == []

    def test_a_fenced_block_protects_every_class_but_its_own_language(self, dl, tmp_path):
        body = "```bash\necho <bench> ${FM_ACTION_BASE_TAG} <https://example.com>\n```\n"

        assert dl.check_mdx_hazards(_doc(tmp_path, body)) == []

    def test_a_file_with_every_class_reports_one_hit_per_class_at_least(self, dl, tmp_path):
        """The fixture the acceptance check runs by hand: one instance of each of the four
        classes in prose, each also present inside backticks or a fence to prove those are
        left alone.
        """
        body = (
            "A placeholder like <bench> breaks here, as does fm__<bench>__nginx and a bare "
            "<3.14.\n\n"
            "A variable like ${FM_ACTION_BASE_TAG} and an attribute list { .lg .middle } "
            "both break too.\n\n"
            "Go to <https://example.com/tokens> for a token.\n\n"
            "## A heading {#a-heading}\n\n"
            "```tree\nroot/\n```\n\n"
            "All fine inside code: `<bench>`, `${FM_ACTION_BASE_TAG}`, `<https://example.com>`, "
            "`{ .lg .middle }`.\n\n"
            "```bash\necho <bench> ${FM_ACTION_BASE_TAG} <https://example.com>\n```\n"
        )
        hits = dl.check_mdx_hazards(_doc(tmp_path, body))

        assert any("raw '<'" in h for h in hits)
        assert any("raw '{'" in h for h in hits)
        assert any("CommonMark autolink" in h for h in hits)
        assert any("heading id" in h for h in hits)
        assert any("fence language" in h for h in hits)
        # Nothing from the all-backticked line or the fenced bash example leaked through.
        assert not any(":11:" in h or ":13:" in h for h in hits)


class TestFlagsExist:
    def test_a_flag_the_cli_does_not_have_is_reported(self, dl, tmp_path):
        unknown = dl.check_flags(_doc(tmp_path, "Run `fm restart --no-such-flag` now.\n"), {"--drain"})

        assert "--no-such-flag" in unknown

    def test_a_real_flag_passes(self, dl, tmp_path):
        assert dl.check_flags(_doc(tmp_path, "Run `fm restart --drain`.\n"), {"--drain"}) == {}

    def test_the_reported_file_is_named_so_the_failure_is_actionable(self, dl, tmp_path):
        unknown = dl.check_flags(_doc(tmp_path, "Use --ghost here.\n"), set())

        assert unknown["--ghost"] == {str(tmp_path / "page.md")}


class TestLiveFlagInventory:
    """The point of reading the CLI instead of a checked-in list: it cannot go stale."""

    def test_the_inventory_comes_from_the_real_cli(self, dl):
        flags = dl.fm_flags()

        assert {"--drain", "--no-drain", "--rolling"} <= flags

    def test_negatable_flags_contribute_both_halves(self, dl):
        flags = dl.fm_flags()

        assert "--push" in flags
        assert "--no-push" in flags

    def test_fmx_flags_are_parsed_from_source_since_it_cannot_be_imported(self, dl):
        """fmx imports supervisor, so a host cannot load it; the flags still have to be known."""
        with pytest.raises(ModuleNotFoundError):
            __import__("fmx.main")

        assert len(dl.fmx_flags()) > 5


class TestVendoredTreesAreIgnored:
    """`just test-fmx` builds Docker/frappe/fmx/.venv, which lands inside the Docker/ glob.

    Both halves of this script broke on it, in opposite directions. The docs glob picked up a
    vendored typer SKILL.md and failed on a flag typer documents about itself: noisy, but it
    announces itself. The flag scan was worse and silent, because every flag it finds becomes
    an ALLOWED name: the inventory went from 176 to 638, so a doc typo could pass by matching
    some flag in an unrelated dependency.
    """

    @pytest.mark.parametrize(
        "part",
        [".venv", "venv", "site-packages", "node_modules", "dist", "build", "__pycache__", ".git"],
    )
    def test_a_vendored_path_component_is_not_ours(self, dl, part):
        assert dl._ours(Path(f"Docker/frappe/fmx/{part}/lib/typer/SKILL.md")) is False

    def test_our_own_paths_are_still_ours(self, dl):
        assert dl._ours(Path("docs/deploy/transports.md")) is True
        assert dl._ours(Path("Docker/frappe/fmx/fmx/commands/restart.py")) is True

    def test_the_docs_glob_excludes_vendored_markdown(self, dl, tmp_path, monkeypatch):
        """Both globs filter, so both are planted: `hand_written` walks docs/ AND Docker/."""
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "real.md").write_text("# ours\n")
        in_docs = tmp_path / "docs" / "node_modules" / "pkg"
        in_docs.mkdir(parents=True)
        (in_docs / "README.md").write_text("# theirs\n")

        (tmp_path / "Docker" / "pkg").mkdir(parents=True)
        (tmp_path / "Docker" / "pkg" / "ours.md").write_text("# ours too\n")
        in_docker = tmp_path / "Docker" / "pkg" / ".venv" / "site-packages"
        in_docker.mkdir(parents=True)
        (in_docker / "SKILL.md").write_text("# theirs\n")
        monkeypatch.chdir(tmp_path)

        found = {p.name for p in dl.hand_written()}

        assert found == {"real.md", "ours.md"}

    def test_the_link_scan_ignores_vendored_markdown(self, dl, tmp_path, monkeypatch):
        """A vendored page's broken links are not ours to report, or to fail CI on."""
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "real.md").write_text("# ours\n")
        vendored = tmp_path / "docs" / ".venv" / "site-packages"
        vendored.mkdir(parents=True)
        (vendored / "SKILL.md").write_text("See [gone](./no-such-file.md) and [abs](/x.md).\n")
        monkeypatch.chdir(tmp_path)

        absolute, broken = dl.check_links()

        assert (absolute, broken) == ([], [])

    def test_the_flag_inventory_excludes_vendored_python(self, dl, tmp_path, monkeypatch):
        """The dangerous direction: a vendored flag would become an allowed name."""
        src = tmp_path / "fmx"
        (src / "fmx").mkdir(parents=True)
        (src / "fmx" / "cli.py").write_text('opt = "--real-fmx-flag"\n')
        vendored = src / ".venv" / "lib" / "site-packages" / "typer"
        vendored.mkdir(parents=True)
        (vendored / "main.py").write_text('opt = "--someone-elses-flag"\n')
        monkeypatch.setattr(dl, "FMX_SRC", src)

        flags = dl.fmx_flags()

        assert "--real-fmx-flag" in flags
        assert "--someone-elses-flag" not in flags

    def test_the_flag_inventory_includes_short_forms_like_dash_p(self, dl, tmp_path, monkeypatch):
        """The host CLI shares fmx's own name and some command names (`restart`, `start`,
        `stop`) with it, so a doc quoting a container command's short flag through a shell
        example needs that flag known too, not just the long ones."""
        src = tmp_path / "fmx"
        (src / "fmx").mkdir(parents=True)
        (src / "fmx" / "start.py").write_text('opt = "--process"\nshort = "-p"\n')
        monkeypatch.setattr(dl, "FMX_SRC", src)

        assert "-p" in dl.fmx_flags()


class TestAnchors:
    def test_an_explicit_id_is_an_anchor(self, dl):
        assert "workers" in dl.anchors_of("## Worker care {#workers}\n")

    def test_a_heading_also_yields_its_auto_slug(self, dl):
        assert "safe-worker-restarts" in dl.anchors_of("## Safe worker restarts\n")

    def test_punctuation_and_code_ticks_are_dropped_from_the_slug(self, dl):
        assert "fm-restart-flags" in dl.anchors_of("### `fm restart`: flags!\n")


class TestLinks:
    @pytest.fixture(autouse=True)
    def _docs_tree(self, tmp_path, monkeypatch):
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "index.md").write_text("# Home\n\n## Real section\n")
        monkeypatch.chdir(tmp_path)

    def _page(self, body: str) -> None:
        Path("docs/page.md").write_text(body)

    def test_a_link_to_a_missing_file_is_broken(self, dl):
        self._page("See [gone](./removed.md).\n")

        _, broken = dl.check_links()
        assert any("missing file" in b for b in broken)

    def test_a_link_to_a_missing_anchor_in_another_page_is_broken(self, dl):
        self._page("See [x](./index.md#not-a-heading).\n")

        _, broken = dl.check_links()
        assert any("missing anchor" in b for b in broken)

    def test_a_same_page_anchor_is_checked_too(self, dl):
        self._page("# Page\n\nSee [x](#not-here).\n")

        _, broken = dl.check_links()
        assert any("same page" in b for b in broken)

    def test_a_good_link_and_anchor_pass(self, dl):
        self._page("See [home](./index.md#real-section).\n")

        absolute, broken = dl.check_links()
        assert (absolute, broken) == ([], [])

    def test_an_absolute_link_is_reported_separately(self, dl):
        self._page("See [x](/docs/index.md).\n")

        absolute, broken = dl.check_links()
        assert absolute
        assert broken == []

    def test_external_links_are_not_fetched_or_judged(self, dl):
        self._page("See [x](https://example.invalid/nope) and [y](mailto:a@b.c).\n")

        assert dl.check_links() == ([], [])

    def test_a_directory_link_resolves_to_its_index_page(self, dl):
        """mkdocs serves `foo/` as `foo/index.md`; a bare directory link is not broken."""
        self._page("See [home](./).\n")

        assert dl.check_links() == ([], [])


class TestFmxCommandInvocations:
    """check_message_commands / check_doc_commands validate `fmx <chain>`, not `fm <chain>`:
    the binary renamed, so these have to recognise the name operators are actually told to
    type. The spec is hand-built rather than `fm_command_spec()`'s live app, same reasoning
    as `TestFlagsExist` passing its own `real` set: fast, and isolated from CLI changes.
    """

    SPEC = {
        (): {"flags": {}, "max_pos": 0, "allow_extra": False, "group": True},
        ("restart",): {"flags": {"--drain": False}, "max_pos": 1, "allow_extra": False, "group": False},
    }

    def test_an_fmx_invocation_with_an_unknown_flag_is_caught_in_docs(self, dl, tmp_path):
        problems = dl.check_doc_commands(_doc(tmp_path, "`fmx restart --ghost`\n"), self.SPEC)

        assert any("--ghost" in p for p in problems)

    def test_an_fmx_invocation_with_a_real_flag_passes_in_docs(self, dl, tmp_path):
        assert dl.check_doc_commands(_doc(tmp_path, "`fmx restart --drain`\n"), self.SPEC) == []

    def test_the_old_name_fm_is_not_validated_here_anymore(self, dl, tmp_path):
        """`fm restart --ghost` is left alone by this check: flagging the retired name itself
        is `check_stale_fm_docs`'s job, not this one's."""
        assert dl.check_doc_commands(_doc(tmp_path, "`fm restart --ghost`\n"), self.SPEC) == []

    def test_a_container_tool_flag_on_a_shared_command_name_is_not_a_false_positive(self, dl, tmp_path):
        """The host CLI's new name collides with the in-container service manager's, which
        already had its own `restart`/`start`/`stop`. A doc line quoting that tool's own flag
        through a shell command (`fmx restart --migrate`) must not be told the host `restart`
        does not own it."""
        problems = dl.check_doc_commands(
            _doc(tmp_path, "`fmx restart --migrate`\n"), self.SPEC, container_flags=frozenset({"--migrate"})
        )

        assert problems == []

    def test_an_fmx_invocation_with_an_unknown_flag_is_caught_in_messages(self, dl, tmp_path, monkeypatch):
        monkeypatch.setattr(dl, "source_strings", lambda: [(tmp_path / "x.py", "Run 'fmx restart --ghost' now.")])

        problems = dl.check_message_commands(self.SPEC)

        assert any("--ghost" in p for p in problems)

    def test_a_container_tool_flag_is_allowed_through_in_messages(self, dl, tmp_path, monkeypatch):
        monkeypatch.setattr(dl, "source_strings", lambda: [(tmp_path / "x.py", "Run 'fmx restart --migrate' now.")])

        problems = dl.check_message_commands(self.SPEC, container_flags=frozenset({"--migrate"}))

        assert problems == []


class TestStaleFmName:
    """A doc or a message that still spells out `fm <command>` is telling someone to type the
    retired name: `check_stale_fm_docs`/`check_stale_fm_messages` catch that drift class."""

    SPEC = {
        (): {"flags": {}, "max_pos": 0, "allow_extra": False, "group": True},
        ("create",): {"flags": {}, "max_pos": 1, "allow_extra": False, "group": False},
    }

    def test_a_planted_fm_create_in_a_doc_is_flagged_as_stale(self, dl, tmp_path):
        problems = dl.check_stale_fm_docs(_doc(tmp_path, "Run `fm create mybench`.\n"), self.SPEC)

        assert any("fm create" in p for p in problems)

    def test_fmx_create_in_a_doc_is_not_flagged(self, dl, tmp_path):
        assert dl.check_stale_fm_docs(_doc(tmp_path, "Run `fmx create mybench`.\n"), self.SPEC) == []

    def test_an_ordinary_sentence_starting_with_fm_is_not_flagged(self, dl, tmp_path):
        """"fm will" has no real command after it, so it reads as prose, not an invocation."""
        assert dl.check_stale_fm_docs(_doc(tmp_path, "fm will not do that.\n"), self.SPEC) == []

    @pytest.mark.parametrize(
        "line",
        [
            "Edit `fm_config.toml` by hand.\n",
            "Tail `fm.log` for details.\n",
            "The `# fm:auth` marker owns that block.\n",
            "The `# fm:maintenance` fragment is managed.\n",
        ],
    )
    def test_identifiers_that_merely_start_with_fm_are_not_flagged(self, dl, tmp_path, line):
        assert dl.check_stale_fm_docs(_doc(tmp_path, line), self.SPEC) == []

    def test_a_planted_fm_create_in_a_message_is_flagged_as_stale(self, dl, tmp_path, monkeypatch):
        monkeypatch.setattr(dl, "source_strings", lambda: [(tmp_path / "x.py", "Run 'fm create mybench' now.")])

        problems = dl.check_stale_fm_messages(self.SPEC)

        assert any("fm create" in p for p in problems)

    def test_fmx_create_in_a_message_is_not_flagged(self, dl, tmp_path, monkeypatch):
        monkeypatch.setattr(dl, "source_strings", lambda: [(tmp_path / "x.py", "Run 'fmx create mybench' now.")])

        assert dl.check_stale_fm_messages(self.SPEC) == []


class TestSourceStringsFStrings:
    """An f-string is parsed as a `JoinedStr`, split into literal fragments around each
    `{...}`: read naively, a flag or a chain an interpolated argument falls in the middle of
    is spread across two pieces of text that neither check below ever sees together.
    """

    def _write(self, tmp_path: Path, code: str) -> None:
        pkg = tmp_path / "frappe_manager" / "commands"
        pkg.mkdir(parents=True)
        (pkg / "x.py").write_text(code)

    def test_a_flag_after_an_interpolated_argument_is_one_string_not_two(self, dl, tmp_path, monkeypatch):
        self._write(tmp_path, 'def warn(bench):\n    return f"Run: fmx restart {bench} --no-such-flag"\n')
        monkeypatch.chdir(tmp_path)

        texts = [text for _, text in dl.source_strings()]

        assert any("fmx restart" in t and "--no-such-flag" in t for t in texts)

    def test_the_flag_split_by_the_interpolation_is_caught_by_check_message_commands(self, dl, tmp_path, monkeypatch):
        self._write(tmp_path, 'def warn(bench):\n    return f"Run: fmx restart {bench} --no-such-flag"\n')
        monkeypatch.chdir(tmp_path)
        spec = {
            (): {"flags": {}, "max_pos": 0, "allow_extra": False, "group": True},
            ("restart",): {"flags": {"--drain": False}, "max_pos": 1, "allow_extra": False, "group": False},
        }

        problems = dl.check_message_commands(spec)

        assert any("--no-such-flag" in p for p in problems)

    def test_a_dynamic_command_name_stays_invisible_by_design(self, dl, tmp_path, monkeypatch):
        """`<value>` stands in for the interpolation, but it is not a real subcommand word, so
        `f"fm {cmd}"` cannot be recovered into a resolved chain: there is no way to know what
        `cmd` will be at lint time. Documented as a limitation, not expected to pass."""
        self._write(tmp_path, 'def warn(cmd):\n    return f"fm {cmd}"\n')
        monkeypatch.chdir(tmp_path)
        spec = {
            (): {"flags": {}, "max_pos": 0, "allow_extra": False, "group": True},
            ("create",): {"flags": {}, "max_pos": 1, "allow_extra": False, "group": False},
        }

        assert dl.check_stale_fm_messages(spec) == []


class TestConfigKeyDocumentedPosition:
    """`check_config_keys`'s "missing" direction used to be a bare substring search over the
    whole page: a field named after a common word (`bind`) passed the moment that word appeared
    ANYWHERE in prose, documented or not. It now has to show up in one of the positions
    `documented_config_keys` already recognises in the other direction.
    """

    def test_a_key_used_only_as_an_ordinary_word_is_still_reported_missing(self, dl, tmp_path, monkeypatch):
        config_dir = tmp_path / "configuration"
        config_dir.mkdir()
        (config_dir / "global.md").write_text("## Networking\n\nPlease bind your proxy to the interface you like.\n")
        monkeypatch.setattr(dl, "CONFIG_DOC_DIR", config_dir)
        monkeypatch.setattr(dl, "persisted_config_fields", lambda: [("global", "bind")])
        monkeypatch.setattr(dl, "all_model_keys", lambda: {"bind"})

        missing, _ = dl.check_config_keys()

        assert any("bind" in m for m in missing)

    def test_a_key_named_in_a_file_key_line_is_recognised(self, dl, tmp_path, monkeypatch):
        config_dir = tmp_path / "configuration"
        config_dir.mkdir()
        (config_dir / "global.md").write_text("## Networking\n\n**File key:** `bind`\n")
        monkeypatch.setattr(dl, "CONFIG_DOC_DIR", config_dir)
        monkeypatch.setattr(dl, "persisted_config_fields", lambda: [("global", "bind")])
        monkeypatch.setattr(dl, "all_model_keys", lambda: {"bind"})

        missing, _ = dl.check_config_keys()

        assert missing == []


class TestUnreachableSubmodelsError:
    """A submodel defined outside `_CONFIG_MODULES` used to be exempted from the whole walk
    with no record anywhere that it happened. `_resolve_nested` now raises unless the model is
    one of `_known_out_of_scope_models`'s two named exemptions, so a new third-file submodel
    gets noticed the day it is added instead of silently losing every one of its keys.
    """

    class _Outsider(BaseModel):
        pass

    def test_a_model_outside_config_modules_with_no_named_exemption_raises(self, dl):
        with pytest.raises(RuntimeError, match="_Outsider"):
            dl._resolve_nested(self._Outsider, "Owner", "field")

    def test_a_named_exemption_is_let_through_without_raising(self, dl, monkeypatch):
        monkeypatch.setattr(dl, "_known_out_of_scope_models", lambda: (self._Outsider,))

        assert dl._resolve_nested(self._Outsider, "Owner", "field") == [self._Outsider]

    def test_a_model_inside_config_modules_is_let_through(self, dl, monkeypatch):
        monkeypatch.setattr(dl, "_CONFIG_MODULES", {self._Outsider.__module__})

        assert dl._resolve_nested(self._Outsider, "Owner", "field") == [self._Outsider]


class TestModelOfWidensAnnotations:
    """`_model_of` used to stop at `Optional`, a list/dict value type: an outer
    `Annotated[X, ...]` or a bare `SubModelA | SubModelB` union fell through as a scalar, and
    every key inside the wrapped/unioned model(s) went unchecked in both directions.
    """

    class _SubA(BaseModel):
        pass

    class _SubB(BaseModel):
        pass

    def test_an_annotated_wrapped_model_is_still_found(self, dl):
        assert dl._model_of(typing.Annotated[self._SubA, "meta"]) == [self._SubA]

    def test_a_bare_union_of_two_models_yields_both(self, dl):
        assert set(dl._model_of(self._SubA | self._SubB)) == {self._SubA, self._SubB}

    def test_optional_still_unwraps_to_the_one_model(self, dl):
        assert dl._model_of(typing.Optional[self._SubA]) == [self._SubA]

    def test_a_plain_scalar_annotation_still_yields_nothing(self, dl):
        assert dl._model_of(str) == []


class TestNavCoverage:
    """check_nav_coverage() replaces docs_to_mdx.py's own validate_nav_covers_docs() once
    the bake deletes that script, so it has to catch what that function catches, in both
    nav worlds it must support: zensical.toml's `nav` table today, and per-folder meta.json
    once docs/ holds .mdx pages (which world is live is read off the filesystem, not passed
    in, so these tests build a whole tmp_path tree rather than monkeypatching the detector).
    """

    def _toml_tree(self, tmp_path: Path, nav_body: str, pages: dict[str, str]) -> None:
        (tmp_path / "zensical.toml").write_text(f'[project]\nnav = [\n{nav_body}\n]\n')
        for rel, body in pages.items():
            p = tmp_path / "docs" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)

    def test_a_page_missing_from_the_toml_nav_fails(self, dl, tmp_path, monkeypatch):
        self._toml_tree(
            tmp_path,
            '  { "Home" = "index.md" },',
            {"index.md": "# Home\n", "orphan.md": "# Orphan\n"},
        )
        monkeypatch.chdir(tmp_path)

        problems = dl.check_nav_coverage()
        assert any("orphan.md" in p and "not reachable" in p for p in problems)

    def test_a_toml_nav_entry_naming_a_missing_page_fails(self, dl, tmp_path, monkeypatch):
        self._toml_tree(
            tmp_path,
            '  { "Home" = "index.md" },\n  { "Ghost" = "ghost.md" },',
            {"index.md": "# Home\n"},
        )
        monkeypatch.chdir(tmp_path)

        problems = dl.check_nav_coverage()
        assert any("ghost.md" in p and "does not exist" in p for p in problems)

    def test_a_correct_toml_tree_passes(self, dl, tmp_path, monkeypatch):
        self._toml_tree(
            tmp_path,
            '  { "Home" = "index.md" },\n'
            '  { "Guides" = [\n'
            '    "guides/index.md",\n'
            '    { "A" = "guides/a.md" },\n'
            "  ]},",
            {"index.md": "# Home\n", "guides/index.md": "# Guides\n", "guides/a.md": "# A\n"},
        )
        monkeypatch.chdir(tmp_path)

        assert dl.check_nav_coverage() == []

    def _json_tree(self, tmp_path: Path) -> Path:
        """One page `index`, one section `guides` with its own page `a`: the minimum tree
        that exercises both an entry resolving to a file and an entry resolving to a folder.
        """
        docs = tmp_path / "docs"
        (docs / "guides").mkdir(parents=True)
        (docs / "index.mdx").write_text("# Home\n")
        (docs / "guides" / "index.mdx").write_text("# Guides\n")
        (docs / "guides" / "a.mdx").write_text("# A\n")
        (docs / "guides" / "meta.json").write_text(json.dumps({"title": "Guides", "pages": ["a"]}))
        return docs

    def test_a_page_missing_from_meta_json_fails(self, dl, tmp_path, monkeypatch):
        docs = self._json_tree(tmp_path)
        (docs / "guides" / "orphan.mdx").write_text("# Orphan\n")
        (docs / "meta.json").write_text(json.dumps({"pages": ["index", "guides"]}))
        monkeypatch.chdir(tmp_path)

        problems = dl.check_nav_coverage()
        assert any("guides/orphan.mdx" in p and "not reachable" in p for p in problems)

    def test_a_meta_json_entry_naming_a_missing_page_fails(self, dl, tmp_path, monkeypatch):
        docs = self._json_tree(tmp_path)
        (docs / "meta.json").write_text(json.dumps({"pages": ["index", "guides", "ghost"]}))
        monkeypatch.chdir(tmp_path)

        problems = dl.check_nav_coverage()
        assert any("ghost.mdx" in p and "does not exist" in p for p in problems)

    def test_a_correct_json_tree_passes(self, dl, tmp_path, monkeypatch):
        docs = self._json_tree(tmp_path)
        (docs / "meta.json").write_text(json.dumps({"pages": ["index", "guides"]}))
        monkeypatch.chdir(tmp_path)

        assert dl.check_nav_coverage() == []


class TestCannotSilentlyPass:
    """A clean report from a broken checkout is the one failure nobody would notice."""

    def test_finding_no_docs_is_an_error_not_a_clean_run(self, dl, monkeypatch):
        monkeypatch.setattr(dl, "hand_written", list)

        assert dl.main() == 2

    def test_an_empty_flag_inventory_is_an_error_not_a_clean_run(self, dl, monkeypatch):
        monkeypatch.setattr(dl, "fm_flags", set)

        assert dl.main() == 2
