#!/usr/bin/env python3
"""Docs checks that mkdocs does not do: dash style, link hygiene, and flags/commands/config
keys that do not exist, in the docs and in the messages fmx prints.

Run via `just docs-lint`. CI runs it on every PR.

Why each check exists, so nobody has to guess before deleting one:

- **Dashes.** House style is no em/en dashes and no ` -- ` connector in prose. Typer help
  text is rendered verbatim, so a dash that lands in a docstring ships to the terminal.
- **Links.** mkdocs happily builds a site full of links to files that do not exist. Every
  removed command leaves a trail of them: deleting `fm deploy` left `docs/commands/index.md`
  pointing at a `deploy.md` that was no longer generated.
- **Flags.** Renaming a flag does not rename it in prose. The real flag set is read from the
  live CLI, not a checked-in list, so this cannot drift: rename a flag and the stale mention
  fails here. Checked in docs AND in fmx's own messages, because a rename rots fastest where
  nothing looks: six stale mentions shipped past a green suite at once, including the refusal
  `fm bake` printed telling the operator to run a flag that had just been renamed. Tests pin
  what a message says, never whether what it says still exists.
- **Doc commands and their flags.** The flat checks above answer "does this flag exist
  ANYWHERE in fmx", not "does the command written next to it own it", and they never ask
  whether the command itself is real. A five-way audit found a renamed subcommand and a flag
  documented on the wrong page in the same pass that the flat checks above passed clean.
  `check_doc_commands` walks `fm_command_spec` per invocation instead, the same machinery
  `check_message_commands` uses on fm's own source, so a chain and its flags are judged
  together, not against the flat union of everything fm accepts anywhere.
- **Config keys, both directions.** Every field a `BenchConfig`/`FMConfigManager` model
  actually writes to disk should have a documented key somewhere under `docs/lookup/configuration/`,
  and every key documented there should come from a real field. Neither direction is implied by the
  flag checks, which only look at `--cli-flags`, not TOML keys: `tools_user`, `tools_password`,
  `backend_subnet_cidr` and `startup_timeout` all went missing from the page at once with
  nothing here to notice until this check existed.
- **The agent skill page.** `docs/lookup/agent-skill.mdx` is generated from
  `frappe_manager/agent_skill/SKILL.md`, the file `fmx self skill` hands an agent with no
  human re-reading it afterwards. `check_skill_page` checks every flag it quotes against the
  live CLI even when it is not written as `fmx ...` on the same line (the `-c` warning in its
  own heredoc section), the one shape `check_doc_commands` cannot resolve.

Generated pages (`docs/lookup/commands/` and `docs/lookup/agent-skill.mdx`) are exempt from
*style* checks, because their content comes from help text or the skill file that this script
cannot fix, but their *links* and the commands/flags they name are checked: that is where a
removed command or a renamed flag shows up first.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# Another tool's flags, named in a message that also names an fm command. The flag is real, it
# just is not ours: fm explains what IT will run on your behalf.
SOURCE_FOREIGN = {
    "--no-setup-db",  # bench new-site, in the external-database flow explanations
}

FMX_SRC = ROOT / "Docker" / "frappe" / "fmx"

# Generated from frappe_manager/agent_skill/SKILL.md; same exemption as docs/lookup/commands below.
AGENT_SKILL_PAGE = Path("docs/lookup/agent-skill.mdx")

# Flags owned by other tools, legitimately named as theirs in our docs.
FOREIGN = {
    # scripts/install.sh, documented on the installation page; it is a shell
    # installer, not a CLI subcommand, so the Typer app never carries these
    "--branch",
    "--username",
    "--non-interactive",
    "--with-docker",
    "--ssh-key-from-github",
    "--dry-run",
    "--yes",
    "-y",
    "--no-modify-path",
    "--pass",
    "--cask",  # brew install --cask
    "--proto",  # curl --proto '=https'
    "--tlsv1",  # curl --tlsv1.2 (parsed up to the dot)
    "--dev-container",  # zed --dev-container, named on the editor-attach page
    # generic, or ours-by-coincidence across many tools
    "--help",
    "--version",
    "--verbose",
    "--debug",
    "--quiet",
    "--force",
    "--yes",
    "--list",
    "--info",
    "--file",
    "--user",
    "--site",
    "--port",
    "--queue",
    "--tail",
    "--from",
    "--reinstall",
    "--upgrade",
    "--log-level",
    "--non-interactive",
    "--challenge-alias",  # acme.sh
    "--db-root-username",
    "--db-root-password",
    "--with-files",  # bench
    "--with-private-files",
    "--with-public-files",
    "--sync-config",  # bench
    "--depth",  # git
    "--fetch-python",  # uv
    "--preload",
    "--threads",
    "--worker-class",
    "--max-requests",  # gunicorn
    "--keep-alive",
    "--worker-tmp-dir",
    "--graceful-timeout",
    "--max-requests-jitter",
    "--host",  # gunicorn
    "--skip-character-set-client-handshake",  # mariadb
    "--load",
    "--platform",
    "--push",
    "--target",
    "--build-arg",
    "--label",  # docker/buildx
    "--format",
    "--signal",  # docker stop
    "--db-instance-identifier",
    "--db-snapshot-identifier",  # aws rds
    "--nocron",
    "--renew",  # acme.sh
}

DASHES = {"\u2014": "em dash", "\u2013": "en dash", "\u2015": "horizontal bar", "\u2012": "figure dash"}

# Every language id (and alias) `@shikijs/langs` ships, plus the ones Shiki special-cases
# instead of shipping a grammar for: "" is a fence with no language (the common case, left
# as plain text), "plaintext"/"txt"/"text"/"plain" are the same thing spelled out, and "ansi"
# is terminal-output colouring, not a grammar. Regenerated with, from `website/`:
# `bun run -e "import('shiki/langs').then(m=>console.log(JSON.stringify(Object.keys(m.bundledLanguages))))"`
KNOWN_SHIKI_LANGS = frozenset(
    {
        "",
        "plaintext",
        "txt",
        "text",
        "plain",
        "ansi",
        "1c", "1c-query", "abap", "actionscript", "actionscript-3", "ada", "adoc", "ahk", "ahk1",
        "ahk2", "angular-html", "angular-ts", "apache", "apex", "apl", "applescript", "ara", "as3",
        "asciidoc", "asm", "astro", "awk", "ballerina", "bash", "bat", "batch", "be", "beancount",
        "berry", "bibtex", "bicep", "bird", "bird2", "blade", "bsl", "c", "c#", "c++", "c3", "cadence",
        "cairo", "cdc", "chapel", "chpl", "cjs", "clarity", "clj", "clojure", "closure-templates",
        "cmake", "cmd", "cobol", "codeowners", "codeql", "coffee", "coffeescript", "common-lisp",
        "console", "coq", "cpp", "cql", "crystal", "cs", "csharp", "css", "csv", "cts", "cue",
        "cypher", "d", "dart", "dax", "desktop", "diff", "docker", "dockerfile", "dotenv",
        "dream-maker", "edge", "elisp", "elixir", "elm", "emacs-lisp", "erb", "erl", "erlang", "f",
        "f#", "f03", "f08", "f18", "f77", "f90", "f95", "fennel", "fish", "fluent", "for",
        "fortran-fixed-form", "fortran-free-form", "fs", "fsharp", "fsl", "ftl", "gd", "gdresource",
        "gdscript", "gdshader", "genie", "gherkin", "git-commit", "git-rebase", "gjs", "gleam",
        "glimmer-js", "glimmer-ts", "glsl", "gn", "gnuplot", "go", "gql", "graphql", "groovy", "gts",
        "hack", "haml", "handlebars", "haskell", "haxe", "hbs", "hcl", "hjson", "hlsl", "hs", "html",
        "html-derivative", "http", "hurl", "hxml", "hy", "imba", "ini", "jade", "java", "javascript",
        "jinja", "jison", "jl", "js", "json", "json5", "jsonc", "jsonl", "jsonnet", "jssm", "jsx",
        "julia", "just", "justfile", "kdl", "kotlin", "kql", "kt", "kts", "kusto", "latex", "lean",
        "lean4", "less", "liquid", "lisp", "lit", "llvm", "log", "logo", "lua", "luau", "make",
        "makefile", "markdown", "marko", "matlab", "mbt", "mbti", "md", "mdc", "mdx", "mediawiki",
        "mermaid", "mips", "mipsasm", "mjs", "mmd", "mojo", "moonbit", "move", "mts", "nar", "narrat",
        "nextflow", "nextflow-groovy", "nf", "nginx", "nim", "nix", "nsis", "nu", "nushell", "objc",
        "objective-c", "objective-cpp", "ocaml", "odin", "openscad", "org", "pascal", "perl", "perl6",
        "php", "pkl", "plsql", "po", "polar", "postcss", "pot", "potx", "powerquery", "powershell",
        "prisma", "prolog", "properties", "proto", "protobuf", "ps", "ps1", "pug", "puppet",
        "purescript", "pwsh", "py", "python", "ql", "qml", "qmldir", "qss", "r", "racket", "raku",
        "razor", "rb", "rbs", "reg", "regex", "regexp", "rel", "riscv", "ron", "rosmsg", "rs", "rst",
        "ruby", "ruby-signature", "rust", "sas", "sass", "scad", "scala", "scheme", "scss", "sdbl",
        "sh", "shader", "shaderlab", "shell", "shellscript", "shellsession", "smalltalk", "smithy",
        "solidity", "soy", "sparql", "spl", "splunk", "sql", "ssh-config", "stata", "styl", "stylus",
        "surql", "surrealql", "svelte", "swift", "system-verilog", "systemd", "talon", "talonscript",
        "tasl", "tcl", "templ", "terraform", "tex", "tf", "tfvars", "toml", "tres", "ts", "ts-tags",
        "tscn", "tsp", "tsv", "tsx", "turtle", "twig", "typ", "typescript", "typespec", "typst", "v",
        "vala", "vb", "verilog", "vhdl", "vim", "viml", "vimscript", "vue", "vue-html", "vue-vine",
        "vy", "vyper", "wasm", "wenyan", "wgsl", "wiki", "wikitext", "wit", "wl", "wolfram", "xml",
        "xsl", "yaml", "yml", "zenscript", "zig", "zsh", "\u6587\u8a00",
    }
)


# Anything under these is somebody else's markdown: a virtualenv, an installed package, a
# node_modules tree. `just test-fmx` builds Docker/frappe/fmx/.venv, which put a vendored
# typer SKILL.md inside the Docker/ glob and failed this check on a flag typer documents
# about itself.
VENDORED = {".venv", "venv", "site-packages", "node_modules", ".git", "dist", "build", "__pycache__"}


def _ours(path: Path) -> bool:
    return not VENDORED.intersection(path.parts)


def hand_written() -> list[Path]:
    """Docs we author. Generated command pages, the skill page, and the changelog are
    excluded from style checks."""
    md = sorted(p for p in Path("docs").rglob("*.mdx") if _ours(p))
    md = [
        p
        for p in md
        if p.parts[:3] != ("docs", "lookup", "commands") and p not in (Path("docs/changelog.mdx"), AGENT_SKILL_PAGE)
    ]
    return md + sorted(p for p in Path("Docker").rglob("*.md") if _ours(p))


def fm_flags() -> set[str]:
    """Every option name the real CLI accepts, read from the live Typer/Click app."""
    import typer.main

    from frappe_manager.catalog import every_command
    from frappe_manager.commands import app

    flags: set[str] = set()
    for cmd in every_command(typer.main.get_command(app)):
        for param in cmd.params:
            flags |= set(param.opts) | set(param.secondary_opts)
    return flags


def fmx_flags() -> set[str]:
    """fmx's options, parsed from source: it imports supervisor, so it cannot load on a host.

    Every string literal that looks like an option declaration counts, including the
    ``"--drain/--no-drain"`` pairs typer uses for negatable flags, and short forms like
    ``"-p"``: a renamed host CLI now shares fmx's own name, so a doc line that quotes a
    container command through it (``fmx start short-worker -p short-worker_1``) needs
    fmx's short flags recognised too, not just its long ones.

    Vendored trees are excluded, and that matters more here than for the docs glob: every
    flag found becomes an ALLOWED name, so sweeping in a venv's site-packages inflates the
    allowlist (176 real flags became 638) and lets a doc typo pass by matching some flag in
    an unrelated dependency.
    """
    flags: set[str] = set()
    for py in FMX_SRC.rglob("*.py"):
        if not _ours(py):
            continue
        try:
            tree = ast.parse(py.read_text())
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for part in node.value.split("/"):
                    if re.fullmatch(r"-{1,2}[a-z][a-z0-9-]*", part):
                        flags.add(part)
    return flags


def check_concepts(real_flags: set[str]) -> list[str]:
    """`catalog.CONCEPTS` is hand-written prose about a CLI that changes underneath it: a flag
    it names must still be one the live app accepts, and an address shape it names must still
    be a metavar some command declares, or the block is teaching an agent a refusal that no
    longer applies.
    """
    import typer.main

    from frappe_manager.catalog import CONCEPTS, every_command
    from frappe_manager.commands import app

    def strings_in(value) -> list[str]:
        if isinstance(value, dict):
            found = []
            for key, val in value.items():
                found.append(key)
                found.extend(strings_in(val))
            return found
        if isinstance(value, list):
            return [s for item in value for s in strings_in(item)]
        return [str(value)]

    problems: list[str] = []

    named_flags = set(re.findall(r"(?<![\w-])-{1,2}[a-z][a-z0-9-]*", " ".join(strings_in(CONCEPTS))))
    for flag in sorted(named_flags - real_flags):
        problems.append(f"CONCEPTS names {flag!r}, which the live CLI does not accept")

    real_metavars = {
        param.metavar
        for cmd in every_command(typer.main.get_command(app))
        for param in cmd.params
        if getattr(param, "metavar", None)
    }
    named_shapes = {shape for shape in CONCEPTS["addresses"] if shape != "note"}
    for shape in sorted(named_shapes - real_metavars):
        problems.append(f"CONCEPTS names address shape {shape!r}, no command declares that metavar")
    # Both directions: a shape the CLI gained and the block never learned is the failure an agent
    # actually hits -- it reads the grammar, types an address outside it, and is refused.
    for shape in sorted(real_metavars - named_shapes):
        problems.append(f"CONCEPTS omits address shape {shape!r}, which a command declares")

    return problems


def anchors_of(text: str) -> set[str]:
    """Heading anchors Fumadocs will emit: explicit ``[#id]`` plus the auto-slug."""
    found: set[str] = set()
    for m in re.finditer(r"^#{1,6}\s+(.*)$", text, re.M):
        heading = m.group(1)
        explicit = re.search(r"\[#([\w-]+)\]\s*$", heading)
        if explicit:
            found.add(explicit.group(1))
        bare = re.sub(r"\[#[\w-]+\]\s*$", "", heading)
        # Fumadocs collapses runs of separators, so a heading naming `--events` slugs to one hyphen.
        found.add(re.sub(r"-+", "-", re.sub(r"[^\w\s-]", "", bare).strip().lower().replace(" ", "-")).strip("-"))
    return found


def check_dashes(files: list[Path]) -> list[str]:
    """A spaced ` -- ` connector in prose, outside a fenced block, outside a backtick span.

    Used to exempt the WHOLE LINE whenever any ``--flag``-looking token appeared anywhere on
    it, so a sentence naming a flag could carry a prose ` -- ` connector elsewhere on the same
    line and never be seen: six shipped that way in docs/commands/index.md and
    docs/deploy/index.md before this was narrowed. A flag has no space after its dashes, so a
    spaced ` -- ` is never one; the only legitimate reason to see one is a quoted flag/command
    example inside backticks on that line, which is what the exemption is narrowed to now.
    """
    hits = []
    for f in files:
        fenced = False
        for i, line in enumerate(f.read_text().splitlines(), 1):
            if line.lstrip().startswith("```"):
                fenced = not fenced
                continue
            if fenced:
                continue  # style is about prose; `--` in a shell example is an argument separator
            for ch, name in DASHES.items():
                if ch in line:
                    hits.append(f"{f}:{i} {name}: {line.strip()[:70]}")
            backticked = [m.span() for m in re.finditer(r"`[^`]*`", line)]
            for m in re.finditer(r"\S -- \S", line):
                if not any(start <= m.start() < end for start, end in backticked):
                    hits.append(f"{f}:{i} prose --: {line.strip()[:70]}")
    return hits


def all_docs() -> list[Path]:
    """Every page docs/**/*.mdx we ship, generated pages included: a stale command or
    flag name shows up in a generated page (its text mirrors live `--help`) exactly as readily
    as in a hand-written one, so the command/flag/link checks all read this same set.
    """
    return sorted(p for p in Path("docs").rglob("*.mdx") if _ours(p))


# docs_to_mdx.py's validate_nav_covers_docs() was the only thing that noticed a page reachable
# from nowhere, and it was deleted along with that script once the bake landed; this reproduces
# the same guarantee somewhere that survives. The nav lives in per-folder meta.json files and
# pages are docs/**/*.mdx, Fumadocs' own form.


def check_nav_coverage() -> list[str]:
    """Every page reachable from the nav, and no nav entry naming a page that does not exist.
    Once the sidebar is the only index Fumadocs renders, a page in neither direction is
    reachable only by search or a direct link, with nothing else noticing that it happened.

    Walks meta.json the way Fumadocs resolves its own page tree: a `pages` entry is either a
    sibling `<entry>.mdx` file or a subfolder carrying its own meta.json, in which case that
    subfolder's index.mdx is what the entry actually reaches, and its meta.json is walked in
    turn. An entry matching neither still gets recorded, as the leaf-page path it would have
    been, so a typo'd entry shows up as a missing file instead of silently reaching nothing.
    A `---Title---` (or bare `---`) entry is a Fumadocs separator, not a page: same regex
    Fumadocs itself resolves it with (`fumadocs-core/dist/dynamic-*.js`), so it never gets
    treated as a missing file.
    """
    docs_dir = Path("docs")
    referenced: set[str] = set()
    separator = re.compile(r"^---(?:\[[^\]]+])?.+---$|^---$")

    def walk(folder: Path) -> None:
        meta_path = folder / "meta.json"
        if not meta_path.exists():
            return
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        for entry in data.get("pages", []):
            if separator.match(entry):
                continue
            sub_folder = folder / entry
            if (sub_folder / "meta.json").exists():
                referenced.add(str((sub_folder / "index.mdx").relative_to(docs_dir)).replace("\\", "/"))
                walk(sub_folder)
            else:
                referenced.add(str((folder / f"{entry}.mdx").relative_to(docs_dir)).replace("\\", "/"))

    walk(docs_dir)
    on_disk = {str(p.relative_to(docs_dir)).replace("\\", "/") for p in docs_dir.rglob("*.mdx")}

    problems = [
        f"meta.json names docs/{p}, which does not exist: fix the nav entry or add the page"
        for p in sorted(referenced - on_disk)
    ]
    problems += [
        f"docs/{p} is not reachable from meta.json: add it to the nav or delete the page"
        for p in sorted(on_disk - referenced)
    ]
    return problems


# A CommonMark autolink: a bare scheme URI or email inside `< >`, the only two shapes that
# make it through a stock markdown parser as a real link today (`<https://x>` renders
# clickable, unlike `<bench>`, which a markdown parser treats as inert text because `bench`
# is not a URI scheme or an email). MDX implements neither shape: every `<` opens JSX, full
# stop, so this needs its own message -- the fix is a markdown link, not a backtick -- and
# its own regex, scanned first so the generic `<` check below never reports the same character
# twice.
_AUTOLINK = re.compile(r"<(?:[a-zA-Z][a-zA-Z0-9+.\-]{1,31}:[^\s<>]*|[^\s<>@]+@[^\s<>]+)>")

# `{#id}` at the end of a heading line: python-markdown's explicit-anchor syntax, written
# constantly in these docs (`anchors_of` above already parses it for the link checker).
# Fumadocs' equivalent is `[#id]` -- brackets, not braces -- because `{` is never inert text
# to MDX; this gets a one-line fix instead of the generic brace message below.
_HEADING_ID = re.compile(r"\{#[\w-]+\}\s*$")
# A lone `<word>` in prose. MDX reads it as a JSX element and fails the build demanding a
# closing tag, which no markdown preview shows: "DB export failed for db name <site>" in a
# changelog entry took the published docs deploy down. Tags we use on purpose are excluded by
# an allowlist rather than by shape, because shape cannot tell them apart.
_BARE_TAG_ALLOWED = {"br", "sub", "sup", "kbd", "video", "details", "summary", "div", "span", "img", "p"}
_BARE_TAG = re.compile(r"<(?!/)(?P<name>[a-z][a-z0-9_-]*)>")


def check_mdx_hazards(files: list[Path]) -> list[str]:
    """Three authoring mistakes MDX will not compile, none of them visible to a markdown
    reader: a CommonMark autolink, a mis-spelled heading anchor, and a fence language Shiki
    has no grammar for.

    A fourth category -- any bare `<` or `{` outside backticks -- was dropped: it assumed
    authoring had NO real JSX, true back when these docs were markdown and `<bench>` was the
    only thing a `<` could be. Authoring is MDX now, so `<Callout>`, `<Card href=...>`,
    `<Tabs items={[...]}>` and their closing tags are the overwhelming majority of every `<`
    and `{` in the corpus (638 of 638 on the first run), and are correct as written. Nothing
    here tells a real unclosed placeholder apart from a legitimate component without parsing
    JSX, which this script does not do.

    - A CommonMark autolink (`<https://example.com>`): valid markdown, a JSX parse error
      under MDX, which has no autolink syntax at all.
    - `{#id}` at the end of a heading: python-markdown's anchor syntax; Fumadocs spells the
      same thing `[#id]`.
    - A fenced block whose language Shiki has no grammar for (`tree`): parses fine, then
      throws at build time inside Fumadocs' syntax highlighter instead of failing here with
      a file and a line number.

    All three are fine inside backticks or a fenced block -- the same prose/code distinction
    `check_dashes` makes, extended here to also read each fence's own language off its
    opening line.
    """
    hits: list[str] = []
    for f in files:
        fenced = False
        in_frontmatter = False
        for i, line in enumerate(f.read_text().splitlines(), 1):
            stripped = line.lstrip()
            # YAML frontmatter is not MDX: a `<benchname>` in a description compiles fine, and
            # flagging it would make the check cry wolf on every page that documents a path.
            if stripped == "---" and (i == 1 or in_frontmatter):
                in_frontmatter = not in_frontmatter
                continue
            if in_frontmatter:
                continue
            if stripped.startswith("```"):
                if not fenced:
                    info = stripped[3:].split()
                    lang = info[0] if info else ""
                    if lang.lower() not in KNOWN_SHIKI_LANGS:
                        hits.append(
                            f"{f}:{i}: fence language {lang!r} -- Shiki has no grammar for it, "
                            f"Fumadocs will throw at build time; use a real language id or drop "
                            f"it for plain text: {line.strip()[:70]}"
                        )
                fenced = not fenced
                continue
            if fenced:
                continue  # these hazards are about prose; code bodies are copied verbatim
            backticked = [m.span() for m in re.finditer(r"`[^`]*`", line)]

            def quoted(pos: int, spans: list = backticked) -> bool:
                return any(start <= pos < end for start, end in spans)

            for m in _AUTOLINK.finditer(line):
                if quoted(m.start()):
                    continue
                hits.append(
                    f"{f}:{i}: CommonMark autolink -- MDX has no autolink syntax, use a real "
                    f"link `[text]({m.group(0)[1:-1]})`: {line.strip()[:70]}"
                )

            for m in re.finditer(r"\{", line):
                if quoted(m.start()):
                    continue
                if _HEADING_ID.match(line, m.start()):
                    hits.append(
                        f"{f}:{i}: heading id `{{#...}}` -- Fumadocs spells this `[#id]`, not "
                        f"`{{#id}}`: {line.strip()[:70]}"
                    )

            for m in _BARE_TAG.finditer(line):
                name = m.group("name")
                # A tag closed on the same line is deliberate JSX, not a stray placeholder.
                if quoted(m.start()) or name in _BARE_TAG_ALLOWED or f"</{name}>" in line:
                    continue
                hits.append(
                    f"{f}:{i}: `{m.group(0)}` reads as a JSX tag and MDX demands a closing one -- "
                    f"backtick it if it is a placeholder: {line.strip()[:70]}"
                )
    return hits


def check_links() -> list[str]:
    """Links whose target file or anchor does not exist.

    docs/ has no relative links left: every internal cross-reference uses a root-absolute
    path (`/understand/deploy-pipeline`), matching Fumadocs' own routing and the identical
    convention JSX hrefs use (`<Card href="/tasks/installing-an-app">`). That used to be flagged as a
    style mistake, back when mkdocs-relative paths were the convention and an absolute one
    usually meant the author had assumed the site root was the repo root; it is the ONLY
    form the real docs use now, so a root-absolute target is resolved against the docs root
    the same way a relative one resolves against the linking page's own folder, and only an
    actually-missing target is reported.

    Both link syntaxes are checked. MDX carries markdown links AND JSX ones
    (`<Card href="/develop/app-management">`), and the JSX kind was invisible here until
    the bake made components the normal way to link a page: the card grid on every section
    index is JSX, so a whole tier of navigation was unchecked.
    """
    all_md = all_docs()
    anchors = {f: anchors_of(f.read_text()) for f in all_md}

    broken: list[str] = []
    for f in all_md:
        text = f.read_text()
        targets = [m.group(1) for m in re.finditer(r"\[[^\]]*\]\(([^)\s]+)", text)]
        targets += [m.group(1) for m in re.finditer(r'href=[\'"]([^\'"]+)[\'"]', text)]
        for target in targets:
            if target.startswith(("http", "mailto:")):
                continue
            rel, _, frag = target.partition("#")
            if not rel:
                if frag and frag not in anchors[f]:
                    broken.append(f"{f}: #{frag} (missing anchor, same page)")
                continue
            base, raw = (Path("docs"), rel[1:]) if rel.startswith("/") else (f.parent, rel)
            # A directory link resolves to its index page, which is what Fumadocs serves.
            if raw == "" or raw.endswith("/"):
                resolved = Path(os.path.normpath(base / (raw + "index.mdx")))
            else:
                resolved = Path(os.path.normpath(base / raw))
                # A route has no file extension of its own (Fumadocs strips it); a real
                # asset (image, etc.) keeps whatever suffix the link already names.
                if not resolved.suffix:
                    paged = resolved.with_suffix(".mdx")
                    resolved = paged if paged.exists() else resolved / "index.mdx"
            if not resolved.exists():
                broken.append(f"{f}: {target} (missing file)")
            elif frag and resolved.suffix == ".mdx" and frag not in anchors.get(resolved, set()):
                broken.append(f"{f}: {target} (missing anchor)")
    return broken


def check_flags(files: list[Path], real: set[str]) -> dict[str, set[str]]:
    unknown: dict[str, set[str]] = {}
    for f in files:
        for m in re.finditer(r"(?<![\w-])(--[a-z][a-z0-9-]{2,})", f.read_text()):
            flag = m.group(1)
            if flag not in real:
                unknown.setdefault(flag, set()).add(str(f))
    return unknown


def source_strings() -> list[tuple[Path, str]]:
    """Every string literal in fm's own source that can REACH AN OPERATOR, with its file.

    Parsed rather than grepped so only real literals count, and docstrings are dropped: they
    explain the code to whoever reads it next, including by naming flags that have since been
    retired ("this owns what `fm update --newrelic` used to"). That is history stated on purpose,
    not an instruction anyone can follow, and failing on it would train people to delete the
    explanation instead of fixing the message.

    An f-string parses as a `JoinedStr`: one `Constant` per literal fragment, one
    `FormattedValue` per `{...}`. Read naively, `f"fmx restart {bench} --no-such-flag"` would
    hand the checks below two disconnected halves, "fmx restart " and " --no-such-flag", and
    neither contains both the command and the flag that follows it. Reconstructed instead: every
    `JoinedStr` becomes ONE string, with `<value>` standing in for each interpolation, so a flag
    or a chain that an argument splits in two is still one piece of text to match. This does NOT
    recover an f-string whose interpolation supplies the COMMAND OR SUBCOMMAND name itself
    (`f"fm {cmd}"`): `<value>` is deliberately not a word a chain-walk would accept, because
    there is no way to know what `cmd` will be at lint time. That case stays invisible; a
    message built that way has to be caught by eye.
    """
    out: list[tuple[Path, str]] = []
    for path in sorted(Path("frappe_manager").rglob("*.py")):
        if not _ours(path):
            continue
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            continue
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        }
        # Direct children of a JoinedStr are read once, reconstructed, below; counting them
        # again as standalone Constants would just be the same text split back into halves.
        joined_fragments = {id(v) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for v in node.values}
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                text = "".join(
                    v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "<value>"
                    for v in node.values
                )
                out.append((path, text))
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
                and id(node) not in joined_fragments
            ):
                out.append((path, node.value))
    return out


def check_source_flags(real: set[str]) -> dict[str, set[str]]:
    """Flags named in fm's own operator-facing instructions that the CLI does not have.

    Docs were checked against the live flag set from the start; MESSAGES were not, and that is
    exactly where a rename rots unseen. A green suite shipped six of them at once, including the
    refusal `fm bake` prints for an image bench, which told the operator to run `--image` after
    that flag had become `--app-image`. Tests pin what a message SAYS, never whether what it says
    still exists.

    Scoped to strings that tell someone to run an fm command, because fm's source is full of
    legitimate third-party flags it passes to docker, git, bench, acme.sh and uv. Widening this to
    every literal reports 58 findings of which ~56 are `docker --filter` and friends, and a check
    that must be skimmed is a check that gets ignored. A flag is only a lie when it sits next to
    the `fm` command that supposedly accepts it.
    """
    unknown: dict[str, set[str]] = {}
    for path, text in source_strings():
        if not re.search(r"(?<![\w-])fm [a-z]", text):
            continue
        for m in re.finditer(r"(?<![\w-])(--[a-z][a-z0-9-]{2,})", text):
            flag = m.group(1)
            if flag not in real:
                unknown.setdefault(flag, set()).add(str(path))
    return unknown


def fm_command_spec() -> dict[tuple[str, ...], dict]:
    """Per-command shape from the live app: its flags, which take a value, and how many
    positionals it accepts.

    The flat flag set above answers "does this flag exist ANYWHERE in fm", which is not the
    question a recovery message raises. `fm ssl add <bench> <domain>` names a real command and
    no flags at all, and Click still refuses it: that command takes ONE combined argument.
    """
    import typer.core
    import typer.main

    from frappe_manager.commands import app

    spec: dict[tuple[str, ...], dict] = {}

    def walk(cmd, path: tuple[str, ...]) -> None:
        flags: dict[str, bool] = {}
        max_pos = 0
        for param in cmd.params:
            if getattr(param, "param_type_name", "") == "option":
                takes_value = not param.is_flag and param.nargs != 0
                for name in list(param.opts) + list(param.secondary_opts):
                    flags[name] = takes_value
            elif getattr(param, "param_type_name", "") == "argument":
                max_pos = 99 if param.nargs == -1 else max_pos + param.nargs
        spec[path] = {
            "flags": flags,
            "max_pos": max_pos,
            # `fm shell` and `fm compose` hand argv to another program; their positionals and
            # unknown flags belong to whatever runs inside.
            "allow_extra": bool(cmd.context_settings.get("allow_extra_args")),
            "group": isinstance(cmd, typer.core.TyperGroup),
        }
        if isinstance(cmd, typer.core.TyperGroup):
            for name, sub in cmd.commands.items():
                walk(sub, (*path, name))

    walk(typer.main.get_command(app), ())
    return spec


# A token that follows a command without being a subcommand: a placeholder to substitute, or a
# concrete example value.
_PLACEHOLDER = re.compile(r"^(<[^>]+>|\{[^}]+\}|[A-Z][A-Z0-9_/:-]*|[a-z0-9][\w.-]*\.(localhost|com|dev|test))$")


def check_message_commands(
    spec: dict[tuple[str, ...], dict], container_flags: frozenset[str] = frozenset()
) -> list[str]:
    """`fmx ...` invocations in fmx's own messages that the CLI would refuse.

    Catches a flag named on a command that does not own it, and the wrong number of
    positionals -- the acme.sh helper told operators to run `fm ssl add <benchname> <domain>`
    and Click answered "Got unexpected extra argument".

    It CANNOT catch a command that is legal by signature and refused by its own body: `fm bake
    BENCH --apps APP:REF` declares both and rejects the pair at runtime. No declaration-based
    checker can see that, so it stays a human rule. Do not widen this docstring without
    widening the check.

    `container_flags` is the OTHER fmx's flag set (see `fmx_flags`): the in-container service
    manager, not this host CLI. The rename gave the host the exact name that tool already used
    for its own `restart`/`start`/`stop`, so a message telling someone to run it from a shell
    (`fmx restart --migrate`) now parses as a host invocation too and needs its flags allowed
    the same way a third-party tool's are in `FOREIGN`.
    """
    problems: list[str] = []
    for path, text in source_strings():
        for match in re.finditer(r"(?<![\w-])fmx ((?:[a-z][a-z0-9-]*)(?: [^\s'\"`,;|&]+)*)", text):
            tokens = match.group(1).split()
            chain: tuple[str, ...] = ()
            index = 0
            while index < len(tokens) and (*chain, tokens[index]) in spec:
                chain = (*chain, tokens[index])
                index += 1
            if not chain or spec[chain]["group"] or spec[chain]["allow_extra"]:
                continue
            shape = spec[chain]
            command = "fmx " + " ".join(chain)
            positionals = 0
            expect_value = False
            for token in tokens[index:]:
                # Messages write flags as prose: a rich tag can be glued on (`--dev[/fm.muted]`),
                # a negatable pair is written `--push/--no-push`, and a trailing bracket belongs
                # to the sentence. Judge the flag, not the punctuation around it.
                token = re.sub(r"\[/?[\w.]+\]", "", token).strip("().,;:'\"`")
                if not token:
                    continue
                if expect_value:
                    expect_value = False
                elif token.startswith("-"):
                    names = token.split("=", 1)[0].split("/")
                    if any(name in FOREIGN or name in container_flags for name in names):
                        continue
                    missing = [name for name in names if name not in shape["flags"]]
                    if missing:
                        problems.append(f"{path}: '{command}' does not accept {', '.join(missing)}")
                        continue
                    expect_value = shape["flags"][names[0]] and "=" not in token
                elif _PLACEHOLDER.match(token):
                    positionals += 1
                else:
                    break
            if positionals > shape["max_pos"]:
                problems.append(
                    f"{path}: '{command}' takes {shape['max_pos']} argument(s), the message passes {positionals}"
                )
    return problems


def check_stale_fm_messages(spec: dict[tuple[str, ...], dict]) -> list[str]:
    """fmx's own messages that still spell out the retired `fm` name for an invocation.

    `fm` still runs (it prints a one-line deprecation warning, see `main.py`) and keeps running
    through 1.0.0, but it will be withdrawn in a later release; a message built with `fm <command>`
    is telling the operator to type the name we are steering them away from. Chain-walked against
    the live spec exactly like `check_message_commands`, so an ordinary sentence ("fm will...",
    "fm also...") never counts, only `fm` followed by a real command does -- the same signal that
    keeps `fm_config.toml`, `fm.log` and the `# fm:` nginx markers out of this, none of them have a
    space after `fm`.
    """
    problems: list[str] = []
    for path, text in source_strings():
        for match in re.finditer(r"(?<![\w-])fm ((?:[a-z][a-z0-9-]*)(?: [^\s'\"`,;]+)*)", text):
            tokens = match.group(1).split()
            chain: tuple[str, ...] = ()
            index = 0
            while index < len(tokens) and (*chain, tokens[index]) in spec:
                chain = (*chain, tokens[index])
                index += 1
            if not chain:
                continue
            command = " ".join(chain)
            problems.append(f"{path}: tells the operator to run 'fm {command}', the retired name; say 'fmx {command}'")
    return problems


def check_doc_commands(
    files: list[Path], spec: dict[tuple[str, ...], dict], container_flags: frozenset[str] = frozenset()
) -> list[str]:
    """`fmx ...` invocations written in the docs, prose or fenced, that the live CLI would
    refuse: an unknown subcommand under a real group, a flag the named command does not own,
    or too many positionals.

    Reuses `fm_command_spec` and the chain-walk from `check_message_commands` rather than a
    second parser. A command whose first word is not real is left alone, same as there: this
    file says "fmx will", "fmx also", "fmx itself" constantly, and treating every one as an
    unknown command would drown the real findings in noise. A dangling, unresolved subcommand
    under a group that DOES exist -- the shape `fm services real-ip` took after the rename to
    `trusted-proxies` -- is only flagged when it is quoted (backticked, or inside a fenced
    block): that is how every genuine command reference in these docs is written, and it is
    the one signal that tells a stale subcommand name apart from an ordinary sentence.

    The flag check is command-specific, unlike `check_flags` above: a flag belongs to the
    chain it is written next to, or to the root callback, or to the `FOREIGN` allowlist, never
    to "some command somewhere". That is what catches a flag copied onto the wrong page.

    `container_flags` carries the OTHER fmx's own flags in the same way: the host CLI shares
    its new name with the in-container service manager, so a doc line showing what to run
    inside a shell (`fmx start short-worker -p short-worker_1`) parses as a host `fmx start`
    invocation and would otherwise be told it does not own `-p`.

    Scans one physical line at a time, which leaves two gaps open rather than closed: a shell
    continuation (`fmx update mybench` ending the line with a trailing backslash, the rest of
    the command continuing on the next) hides a flag written on that next line from the chain
    it belongs to, since the scan never joins the two lines back together; and a 4-space-indented
    code block that is NOT also fenced -- the shape mkdocs renders as code inside an admonition
    body -- is never treated as "quoted", so a dangling subcommand written that way does not
    trip the leftover-subcommand check above even though a reader would read it as a real
    command. Both are left as gaps rather than joined/widened: a continuation-aware scanner has
    to track fence state across a join without losing line numbers for the report, and treating
    every 4-space indent as code would also catch an ordinary nested-list continuation line,
    turning an everyday sentence into a false "not a real command".
    """
    problems: list[str] = []
    root_flags = spec[()]["flags"]
    for f in files:
        fenced = False
        for lineno, line in enumerate(f.read_text().splitlines(), 1):
            if line.lstrip().startswith("```"):
                fenced = not fenced
                continue
            backticks = [m.span() for m in re.finditer(r"`[^`]*`", line)]

            def quoted(pos: int, fenced: bool = fenced, spans: list = backticks) -> bool:
                return fenced or any(start <= pos < end for start, end in spans)

            for match in re.finditer(r"(?<![\w-])fmx ((?:[a-z][a-z0-9-]*)(?: [^\s'\"`,;|&]+)*)", line):
                tokens = match.group(1).split()
                chain: tuple[str, ...] = ()
                index = 0
                while index < len(tokens) and (*chain, tokens[index]) in spec:
                    chain = (*chain, tokens[index])
                    index += 1
                if not chain:
                    continue
                shape = spec[chain]
                command = "fmx " + " ".join(chain)
                quoted_invocation = quoted(match.start(1))
                if shape["group"]:
                    if shape["allow_extra"]:
                        continue
                    leftover = tokens[index] if index < len(tokens) else None
                    if leftover and re.match(r"^[a-z][a-z0-9-]*$", leftover) and quoted_invocation:
                        problems.append(f"{f}:{lineno}: '{command} {leftover}' is not a real command")
                    continue
                if shape["allow_extra"]:
                    continue
                positionals = 0
                expect_value = False
                for token in tokens[index:]:
                    token = re.sub(r"\[/?[\w.]+\]", "", token).strip("().,;:'\"`|")
                    if not token:
                        continue
                    if expect_value:
                        expect_value = False
                    elif token.startswith("-"):
                        names = token.split("=", 1)[0].split("/")
                        if any(name in FOREIGN or name in root_flags or name in container_flags for name in names):
                            continue
                        missing = [name for name in names if name not in shape["flags"]]
                        if missing:
                            problems.append(f"{f}:{lineno}: '{command}' does not accept {', '.join(missing)}")
                            continue
                        expect_value = shape["flags"][names[0]] and "=" not in token
                    elif _PLACEHOLDER.match(token):
                        positionals += 1
                    elif quoted_invocation and re.match(r"^[a-z][\w.-]*$", token):
                        # A bench/site/domain name written in plain lowercase inside a quoted
                        # or fenced invocation (`fm bake mybench --app-image ...`), which fm's
                        # own messages never do but these docs do constantly. Lets the scan
                        # reach a later flag without counting it as a declared positional, so
                        # it cannot inflate the max_pos check below on its own.
                        continue
                    else:
                        break
                if positionals > shape["max_pos"]:
                    problems.append(
                        f"{f}:{lineno}: '{command}' takes {shape['max_pos']} argument(s), "
                        f"the text passes {positionals}"
                    )
    return problems


def check_skill_page(real: set[str], spec: dict[tuple[str, ...], dict], container_flags: frozenset[str]) -> tuple[int, list[str]]:
    """The generated skill page is read raw by an agent with nobody proofreading it afterwards,
    so a renamed flag or subcommand it names must fail loudly here instead. `check_doc_commands`
    above already resolves every `fmx ...` invocation against the live command spec; reused
    directly rather than re-walking `fm_command_spec` a second way. This adds the one shape that
    check cannot see: a flag quoted on its own with no `fmx ` token on the same line, the skill's
    `-c` warning in its heredoc section being exactly that. Returns the number of standalone
    flags scanned alongside the problems, so a regex that silently stops matching cannot read
    as a clean page.
    """
    if not AGENT_SKILL_PAGE.exists():
        return 0, [f"{AGENT_SKILL_PAGE} is missing: run `just docs-gen`"]
    problems = check_doc_commands([AGENT_SKILL_PAGE], spec, container_flags=container_flags)
    checked = 0
    fenced = False
    for lineno, line in enumerate(AGENT_SKILL_PAGE.read_text().splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        for m in re.finditer(r"`(-{1,2}[a-z][a-z0-9-]*)`", line):
            checked += 1
            flag = m.group(1)
            if flag not in real:
                problems.append(f"{AGENT_SKILL_PAGE}:{lineno}: unknown flag {flag}")
    return checked, problems


def check_stale_fm_docs(files: list[Path], spec: dict[tuple[str, ...], dict]) -> list[str]:
    """Docs that still tell the reader to type the retired `fm` name instead of `fmx`.

    Same chain-walk as `check_doc_commands`, against `fm ` instead of `fmx `. A line that
    resolves to a real command under the old name is stale regardless of whether its flags
    would also be valid: the instruction itself names the wrong binary. Unlike the dangling-
    subcommand case in `check_doc_commands`, this does not require the invocation to be
    quoted -- `fm` has no in-container namesake to confuse it with, so a resolved chain is
    unambiguous wherever it appears. The caller excludes changelog.mdx the same way it does for
    `check_doc_commands`, since that file names `fm` on purpose as shipped history.

    Same one-line-at-a-time scan as `check_doc_commands`, so the same shell-continuation gap
    applies here too: `fm services` ending a line with a trailing backslash, the rest of the
    chain alone on the next line, never resolves, because the two halves are never joined back
    into one piece of text to match.
    """
    problems: list[str] = []
    for f in files:
        for lineno, line in enumerate(f.read_text().splitlines(), 1):
            for match in re.finditer(r"(?<![\w-])fm ((?:[a-z][a-z0-9-]*)(?: [^\s'\"`,;]+)*)", line):
                tokens = match.group(1).split()
                chain: tuple[str, ...] = ()
                index = 0
                while index < len(tokens) and (*chain, tokens[index]) in spec:
                    chain = (*chain, tokens[index])
                    index += 1
                if not chain:
                    continue
                command = " ".join(chain)
                problems.append(f"{f}:{lineno}: uses the retired name 'fm {command}'; say 'fmx {command}'")
    return problems



CONFIG_DOC_DIR = Path("docs/lookup/configuration")

# model_of/unwrap below stop recursing at these two files' boundary: a nested model defined
# elsewhere (SSLCertificate, DNSProviderConfig) is out of scope for THIS check, which reads
# only frappe_manager/site_manager/bench_config.py and frappe_manager/metadata_manager.py.
_CONFIG_MODULES = {"frappe_manager.site_manager.bench_config", "frappe_manager.metadata_manager"}

# A key that collides by name between a site-scoped field and a global one (the bench's own
# `[sites."<name>".auth]` reuses `WebAuthConfig`, same as the bench-wide `[auth]`) is checked
# against text found only in a `sites."..."`-scoped section, never the whole page, which is the
# only way a per-site `upload_limit` missing from every such section is told apart from the
# bench-level key of the same name having its own heading. These two are documented only by
# the cross-reference in "Per-site auth" ('same keys as `[auth]` except...'), whose own example
# shows web/user/password but not the allow lists.
SITE_CONFIG_KEY_ALLOWLIST: dict[str, str] = {
    "allow_ips": "Per-site auth refers to [auth] by name instead of relisting its keys.",
    "allow_paths": "same reference as allow_ips.",
    "serve_admin_tools": "named only in the lead prose sentence's dotted path and a toml "
    "example under 'Per-site admin tools', never a key table row/heading/File key line/bullet.",
}

# Keys `documented_config_keys` cannot see because the page names them only through an inline
# `key = value` backtick, a toml example, or another row's own Meaning/description column, never
# a key table row, a backticked heading, a `**File key:**` line, or a bulleted key -- the four
# positions that function recognises. Each is genuinely documented; widening the parser to catch
# an inline example is not worth it, because a bare `key = value` backtick or a fenced-toml
# assignment line is indistinguishable from an unrelated field shown for context: the "Bench
# config (bench_config.toml)" quick-reference example two sections up shows `domain`, `ssl_type`,
# `challenge_type` and `acme_client`, all SSLCertificate fields out of scope for this check, the
# same way.
GLOBAL_CONFIG_KEY_ALLOWLIST: dict[str, str] = {
    "before_migrate": "named only in the `hooks` row's own Meaning column, not a Key column.",
    "after_migrate": "same `hooks` row as before_migrate.",
    "before_restart": "same `hooks` row as before_migrate.",
    "after_restart": "same `hooks` row as before_migrate.",
    "after_switch": "same `hooks` row as before_migrate.",
    "keep_backup_sessions": "named only in the `[prune]` section's inline **Defaults:** line and a toml example.",
    "keep_log_archives": "same **Defaults:** line as keep_backup_sessions.",
    "rotate_logs_over": "same **Defaults:** line as keep_backup_sessions.",
    "max_size": "named only in prose ('Each of `max_size` and `max_files` inherits...') and a toml example.",
    "max_files": "same prose sentence as max_size.",
    "last_at": "named only in prose ('`[deployments]` holds `last_at`...') and a toml example.",
    "last_migration_date": "named only in the `[schema]` toml example, never alone in text.",
    "version": "same `[schema]` toml example as last_migration_date, never alone in text.",
}

# Keys that live in Frappe's own `common_site_config.json`, not in any fmx model. fmx computes
# and writes them (see `BenchSupervisor`), so the config reference is where an operator looks for
# them, but no `BenchConfig` field will ever back them and this check would call every one a
# documentation error.
FRAPPE_OWNED_KEYS: frozenset[str] = frozenset(
    {"gunicorn_workers", "gunicorn_threads", "gunicorn_max_requests", "http_timeout"}
)


def _unwrap_optional(ann):
    """Strip `Optional[X]` and `Annotated[X, ...]` wrappers down to the type actually stored,
    repeating until neither applies: `Annotated[Optional[X], ...]` and `Optional[Annotated[X,
    ...]]` both end at `X`. A bare `Union` of several non-`None` types (no wrapper to strip) is
    returned as-is, for `_model_of` to walk every member of.
    """
    import types
    import typing

    while True:
        if typing.get_origin(ann) is typing.Annotated:
            ann = typing.get_args(ann)[0]
            continue
        # `A | B` is `types.UnionType` before 3.14, which merged it into `typing.Union`.
        if typing.get_origin(ann) in (typing.Union, types.UnionType):
            args = [a for a in typing.get_args(ann) if a is not type(None)]
            if len(args) == 1:
                ann = args[0]
                continue
        return ann


def _model_of(ann) -> list[type]:
    """Every `BaseModel` subclass this annotation could hold on disk: through `Optional`, a
    list/dict value type, an `Annotated[X, ...]` wrapper, and a bare `SubModelA | SubModelB`
    union (a discriminated union, each member a real shape the same TOML table could take) --
    every member is walked, not just the first, so a key that exists on only one branch is
    still checked. Returns a list rather than one type or `None` because of that last case:
    a plain field returns `[]`, same meaning the old `None` carried.
    """
    import types
    import typing

    from pydantic import BaseModel

    ann = _unwrap_optional(ann)
    origin = typing.get_origin(ann)
    if origin in (list, set, frozenset):
        args = typing.get_args(ann)
        return _model_of(args[0]) if args else []
    if origin is dict:
        args = typing.get_args(ann)
        return _model_of(args[1]) if len(args) == 2 else []
    if origin in (typing.Union, types.UnionType):
        models: list[type] = []
        for arg in typing.get_args(ann):
            models.extend(_model_of(arg))
        return models
    if isinstance(ann, type) and issubclass(ann, BaseModel):
        return [ann]
    return []


def _known_out_of_scope_models() -> tuple[type, ...]:
    """The model types this check deliberately will not walk into (see `_CONFIG_MODULES`
    above): matched by class identity, not by module string, so a submodel added in a THIRD
    file is never silently exempted the same way -- `_resolve_nested` raises on it instead.
    """
    from frappe_manager.ssl_manager.certificate import SSLCertificate
    from frappe_manager.ssl_manager.dns_provider import DNSProviderConfig

    return (SSLCertificate, DNSProviderConfig)


def _resolve_nested(ann, owner: str, field_name: str) -> list[type]:
    """`_model_of(ann)`, but a model outside `_CONFIG_MODULES` is only ever allowed through if
    it is one of `_known_out_of_scope_models`'s two named exemptions. Anything else is a model
    this check has never heard of walking past, which used to mean every one of its fields was
    silently exempted with no record of why; now it is a hard failure instead, so a submodel
    placed in a new third file gets noticed the day it is added, not never.
    """
    nested = _model_of(ann)
    for model in nested:
        if model.__module__ not in _CONFIG_MODULES and model not in _known_out_of_scope_models():
            raise RuntimeError(
                f"{owner}.{field_name} holds {model.__module__}.{model.__qualname__}, a model "
                "outside _CONFIG_MODULES with no recorded exemption in _known_out_of_scope_models(); "
                "add its module to _CONFIG_MODULES, or extend the exemption deliberately -- it "
                "cannot pass this check unexamined."
            )
    return nested


def persisted_config_fields() -> list[tuple[str, str]]:
    """Every `(scope, key)` a `BenchConfig`/`FMConfigManager` field actually writes to disk.

    `scope` is ``"site"`` for a field reached through `BenchConfig.sites` (one bench_config.toml
    can serve several sites) and ``"global"`` for everything else. Stops, by rule rather than by
    allowlist, at `NOT_WRITTEN_TO_DISK`, the global config's equivalent `GLOBAL_NOT_WRITTEN`
    (gen_config_example.py), and any field pydantic itself excludes from `model_dump`
    (`Field(..., exclude=True)`) -- `set_default_site` is create-time-only this second way and
    is not in `NOT_WRITTEN_TO_DISK`, so checking the field's own `exclude` flag catches it where
    the named list alone would not. Also stops at a nested model defined outside these two files
    (see `_CONFIG_MODULES`), UNLESS that model is outside `_known_out_of_scope_models` too, in
    which case `_resolve_nested` raises rather than exempting it silently.
    """
    from frappe_manager.metadata_manager import FMConfigManager
    from frappe_manager.site_manager.bench_config import NOT_WRITTEN_TO_DISK, BenchConfig
    from gen_config_example import GLOBAL_NOT_WRITTEN

    found: list[tuple[str, str]] = []
    seen: set[tuple[type, str]] = set()

    def walk(model, scope: str, exclude: frozenset) -> None:
        if (model, scope) in seen:
            return
        seen.add((model, scope))
        for name, field in model.model_fields.items():
            if name in exclude or field.exclude:
                continue
            nested = _resolve_nested(field.annotation, model.__qualname__, name)
            in_scope = [m for m in nested if m.__module__ in _CONFIG_MODULES]
            for m in in_scope:
                walk(m, "site" if name == "sites" else scope, frozenset())
            if len(in_scope) < len(nested) or not nested:
                found.append((scope, field.alias or name))

    walk(BenchConfig, "global", NOT_WRITTEN_TO_DISK)
    walk(FMConfigManager, "global", GLOBAL_NOT_WRITTEN)
    return found


def all_model_keys() -> set[str]:
    """Every TOML key name reachable from the two root configs, `NOT_WRITTEN_TO_DISK` fields
    included: used only to check the OTHER direction (a key the docs claim exists that no
    field backs at all), where a field fm merely does not write is still a real name to find.
    """
    from frappe_manager.metadata_manager import FMConfigManager, recognised_fm_config_keys
    from frappe_manager.site_manager.bench_config import (
        BenchConfig,
        recognised_bench_config_keys,
        recognised_deployments_keys,
        recognised_ssl_keys,
    )

    keys: set[str] = set()
    seen: set[type] = set()

    def walk(model) -> None:
        if model in seen:
            return
        seen.add(model)
        for name, field in model.model_fields.items():
            keys.add(field.alias or name)
            for nested in _resolve_nested(field.annotation, model.__qualname__, name):
                if nested.__module__ in _CONFIG_MODULES:
                    walk(nested)

    walk(BenchConfig)
    walk(FMConfigManager)
    keys |= recognised_bench_config_keys() | recognised_ssl_keys() | recognised_deployments_keys()
    keys |= recognised_fm_config_keys()
    return keys


def documented_config_keys(doc_text: str) -> set[str]:
    """Key names the page claims to document: a `**File key:**` line, a `| Key | ... |` table,
    a dotted-name heading (`` `network.subnet_cidr` `` or the site-scoped `` `[sites."<site>"].x` ``),
    or a `- `key`: ...` field list.

    SSL certificate and DNS-provider fields are skipped on purpose: those live on
    `SSLCertificate`/`DNSProviderConfig`, outside the two files this check reads models from, so
    a key named only there is out of scope for this check, not a mismatch.
    """
    keys: set[str] = set()
    ident = re.compile(r"`([a-z][a-z0-9_]*)`")
    dotted = re.compile(r"`[a-z][a-z0-9_.]*\.([a-z][a-z0-9_]*)`")
    site_scoped = re.compile(r"`\[sites\.[^\]]*\]\.([a-z][a-z0-9_]*)`")
    bullet = re.compile(r"^\s*-\s*`([a-z][a-z0-9_]*)`\s*:")

    headings = list(re.finditer(r"^#{2,4}\s+(.*)$", doc_text, re.M))
    for idx, h in enumerate(headings):
        end = headings[idx + 1].start() if idx + 1 < len(headings) else len(doc_text)
        heading_text = h.group(1)
        block = doc_text[h.start() : end]
        skip_bullets = bool(re.search(r"ssl certificates|dns providers", heading_text, re.I))

        if heading_text.startswith("`"):
            keys |= set(dotted.findall(heading_text))
            keys |= set(site_scoped.findall(heading_text))
            bare = re.match(r"^`([a-z][a-z0-9_]*)`", heading_text)
            if bare:
                keys.add(bare.group(1))

        in_table = False
        for line in block.splitlines():
            if "**File key:**" in line:
                keys |= set(ident.findall(line.split("**File key:**", 1)[1]))
            elif not skip_bullets and bullet.match(line):
                keys.add(bullet.match(line).group(1))
            if re.match(r"\|\s*Key\s*\|", line):
                in_table = True
                continue
            if in_table:
                if not line.strip().startswith("|"):
                    in_table = False
                elif not re.match(r"\|\s*-{2,}", line):
                    cell = line.split("|")[1].strip()
                    m = ident.match(cell)
                    if m:
                        keys.add(m.group(1))
    return keys


def check_config_keys() -> tuple[list[str], list[str]]:
    """Every persisted model field documented, and every documented key backed by a field.

    This is what would have caught `tools_user`, `tools_password`, `backend_subnet_cidr` and
    `startup_timeout` all missing from the configuration reference at once: each is a real
    field on a model that already has a page, which neither the flag checks above nor mkdocs
    itself has any reason to notice.
    "Documented" means `documented_config_keys` recognises the key: a table row, a backticked
    heading, a `**File key:**` line, or a bulleted key, never a bare substring match over the
    whole page. A field named after a common word (`bind`, `theme`, `name`, `containers`) used
    to pass this direction for free the moment that word appeared ANYWHERE in prose, which is
    not being documented, it is coincidence. `SITE_CONFIG_KEY_ALLOWLIST`/`GLOBAL_CONFIG_KEY_ALLOWLIST`
    name the keys that are genuinely documented but not through one of those four positions.

    The reference split into one page per subject (`docs/lookup/configuration/*.mdx`); every
    key lives on exactly one page, so concatenating all of them in a stable order reproduces the
    single page this check used to read, headings and all, with no change to the regexes below.
    """
    if not CONFIG_DOC_DIR.is_dir():
        return [], []
    doc_text = "\n".join(p.read_text() for p in sorted(CONFIG_DOC_DIR.glob("*.mdx")))
    site_blocks = []
    headings = list(re.finditer(r"^#{2,4}\s+.*$", doc_text, re.M))
    for idx, h in enumerate(headings):
        end = headings[idx + 1].start() if idx + 1 < len(headings) else len(doc_text)
        block = doc_text[h.start() : end]
        if 'sites."' in block:
            site_blocks.append(block)
    site_text = "\n".join(site_blocks)

    global_documented = documented_config_keys(doc_text)
    site_documented = documented_config_keys(site_text)

    missing: list[str] = []
    for scope, key in sorted(set(persisted_config_fields())):
        if scope == "site" and key in SITE_CONFIG_KEY_ALLOWLIST:
            continue
        if scope == "global" and key in GLOBAL_CONFIG_KEY_ALLOWLIST:
            continue
        documented = site_documented if scope == "site" else global_documented
        if key not in documented:
            missing.append(f"{CONFIG_DOC_DIR}: {scope} key `{key}` has no model field documented on this page")

    model_keys = all_model_keys()
    unknown = [
        f"{CONFIG_DOC_DIR}: documents `{key}`, which no BenchConfig/FMConfigManager field produces"
        for key in sorted(global_documented - model_keys - FRAPPE_OWNED_KEYS)
    ]
    return missing, unknown


def main() -> int:
    os.chdir(ROOT)
    files = hand_written()
    all_files = all_docs()
    # changelog.mdx is append-only history: it names retired commands and flags on purpose
    # ("`fm services real-ip` becomes `fm services trusted-proxies`"), so it is excluded from
    # the command/flag resolution check the same way it is excluded from style checks.
    command_check_files = [p for p in all_files if p != Path("docs/changelog.mdx")]
    fm, fmx = fm_flags(), fmx_flags()

    # A silent no-op is worse than a failure: an empty glob or a CLI that stopped importing
    # would otherwise report a clean run and let anything through.
    if len(files) < 10 or len(fm) < 50:
        print(f"docslint is not working: {len(files)} docs, {len(fm)} fm flags, {len(fmx)} fmx flags")
        return 2

    dash_hits = check_dashes(files)
    mdx_hazards = check_mdx_hazards(all_files)
    broken = check_links()
    unknown = check_flags(files, fm | fmx | FOREIGN)
    unknown_src = check_source_flags(fm | fmx | FOREIGN | SOURCE_FOREIGN)
    nav_problems = check_nav_coverage()

    for label, items in (
        ("dash violations", dash_hits),
        ("broken links", broken),
        ("nav coverage gaps", nav_problems),
    ):
        print(f"{label}: {len(items)}")
        for line in items[:12]:
            print(f"  {line}")
    print(f"flags in docs that exist in neither fm nor fmx: {len(unknown)}")
    for flag, where in sorted(unknown.items()):
        print(f"  {flag:<32} {sorted(where)[:2]}")
    print(f"flags in fm's own messages that the CLI does not have: {len(unknown_src)}")
    for flag, where in sorted(unknown_src.items()):
        print(f"  {flag:<32} {sorted(where)[:2]}")

    # Every hit here is a real build failure: check_mdx_hazards only reports what parses
    # as broken MDX (autolinks, `{#id}`, an unknown fence language), not plain JSX usage.
    print(f"MDX hazards in docs/: {len(mdx_hazards)}")
    for line in mdx_hazards:
        print(f"  {line}")

    spec = fm_command_spec()
    bad_commands = check_message_commands(spec, container_flags=fmx)
    print(f"fmx commands in fmx's own messages that would be refused: {len(bad_commands)}")
    for line in bad_commands[:12]:
        print(f"  {line}")

    bad_doc_commands = check_doc_commands(command_check_files, spec, container_flags=fmx)
    print(f"fmx commands/flags written in the docs that the CLI would refuse: {len(bad_doc_commands)}")
    for line in bad_doc_commands[:40]:
        print(f"  {line}")

    skill_checked, skill_problems = check_skill_page(fm | fmx | FOREIGN, spec, container_flags=fmx)
    if skill_checked < 10:
        # A parser that silently stops matching would otherwise report "0 problems" and read
        # as clean; this is the same guard as the docs/fm-flags check above, scoped to the page
        # an agent reads with nobody else checking it afterwards.
        skill_problems.append(f"{AGENT_SKILL_PAGE}: only {skill_checked} standalone flags scanned, expected 10+")
    print(f"skill page ({AGENT_SKILL_PAGE}): {skill_checked} standalone flags checked, {len(skill_problems)} problem(s)")
    for line in skill_problems[:40]:
        print(f"  {line}")

    stale_messages = check_stale_fm_messages(spec)
    print(f"fmx's own messages that still tell the operator to run the retired 'fm' name: {len(stale_messages)}")
    for line in stale_messages[:12]:
        print(f"  {line}")

    stale_docs = check_stale_fm_docs(command_check_files, spec)
    print(f"docs that still tell the reader to run the retired 'fm' name: {len(stale_docs)}")
    for line in stale_docs[:40]:
        print(f"  {line}")

    missing_keys, unknown_keys = check_config_keys()
    print(f"persisted config fields undocumented in docs/lookup/configuration/: {len(missing_keys)}")
    for line in missing_keys[:40]:
        print(f"  {line}")
    print(f"documented config keys with no backing model field: {len(unknown_keys)}")
    for line in unknown_keys[:40]:
        print(f"  {line}")

    bad_concepts = check_concepts(fm)
    print(f"CONCEPTS disagreeing with the live CLI's flags or address shapes: {len(bad_concepts)}")
    for line in bad_concepts[:12]:
        print(f"  {line}")

    failed = bool(
        dash_hits
        or mdx_hazards
        or broken
        or unknown
        or unknown_src
        or bad_commands
        or bad_doc_commands
        or skill_problems
        or stale_messages
        or stale_docs
        or missing_keys
        or unknown_keys
        or bad_concepts
        or nav_problems
    )
    if not failed:
        print(f"\nclean: {len(files)} hand-written docs checked against {len(fm | fmx)} real flags")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
