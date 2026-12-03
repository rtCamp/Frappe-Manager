#!/usr/bin/env python3
"""Generate website/content/docs/**/*.mdx + meta.json from docs/**/*.md.

docs/**/*.md (mkdocs-material/zensical markdown) is the only authoring source;
this script never writes there. The `nav` table in zensical.toml is the only
source for sidebar order and section titles, so it is parsed, not duplicated.

Every docs/**/*.md file must appear in nav exactly once, and every nav entry
must point at a file that exists -- a mismatch is the one case this script
refuses to paper over, since a silently-dropped page is worse than a build
that stops to say so.

Run: uv run python scripts/docs_to_mdx.py   (also: just docs-mdx)
"""

from __future__ import annotations

import json
import posixpath
import re
import shutil
import sys
import tomllib
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"
OUT_DIR = REPO_ROOT / "website" / "content" / "docs"
# Where the generated content/docs tree is actually mounted as a route.
# Site root today (docs/llms.txt, the CLI's own printed doc URL, and every
# page's canonical tag all point at the root, not /docs); "" here is what
# makes that true. If the mount point ever moves again, this is the one
# line that needs to change -- hrefs and the asset copy destination both
# derive from it, nothing else hardcodes the prefix.
DOCS_ROUTE_PREFIX = ""
PUBLIC_DIR = REPO_ROOT / "website" / "public" / DOCS_ROUTE_PREFIX.lstrip("/")
# Fixed regardless of DOCS_ROUTE_PREFIX, so a prefix change can find and
# remove what a previous run copied to the OLD PUBLIC_DIR.
PUBLIC_ROOT = REPO_ROOT / "website" / "public"
ASSET_MANIFEST = PUBLIC_ROOT / ".docs-to-mdx-assets.json"
TOML_PATH = REPO_ROOT / "zensical.toml"


class ConversionError(Exception):
    pass


def fail(path: Path, msg: str) -> NoReturn:
    rel = path.relative_to(REPO_ROOT) if path.is_absolute() else path
    raise ConversionError(f"{rel}: {msg}")


# Fumadocs' Callout only has five types; mkdocs-material's seven admonition
# kinds have to collapse onto them. "tip"->"idea" and "important"->"warn" are
# the closest semantic match, not an exact one.
ADMONITION_TYPE = {
    "note": "info",
    "info": "info",
    "example": "info",
    "tip": "idea",
    "warning": "warn",
    "important": "warn",
    "danger": "error",
}

STATS = {
    "pages": 0,
    "callouts": 0,
    "tab_groups": 0,
    "card_grids": 0,
    "cards": 0,
    "steps_groups": 0,
    "heading_steps": 0,
    "components": 0,
    "property_meta": 0,
    "anchors": 0,
    "icons_dropped": 0,
    "plain_grid_divs_dropped": 0,
    "annotate_divs_dropped": 0,
    "frontmatter_dropped": 0,
    "angle_escapes": 0,
}
STEPS_PAGES: list[str] = []
PROPERTY_META_PAGES: dict[str, int] = {}
NON_MD_LINKS: list[str] = []
ASSET_PATHS: set[str] = set()
HEADING_IDS: set[str] = set()  # reset per page in convert_page()

# --------------------------------------------------------------------------
# nav


@dataclass
class NavPage:
    title: str | None  # None for a section's own bare index.md entry
    path: str  # relative to docs/, e.g. "guides/app-management.md"


@dataclass
class NavSection:
    title: str
    folder: str
    index_path: str
    # A section holds pages and, one level deep, sub-sections: Fumadocs reads a
    # nested folder's own meta.json, so the nesting the sidebar shows is the
    # nesting on disk. Deeper than one level is refused, not because Fumadocs
    # cannot do it, but because a docs sidebar three levels deep stops being
    # navigable.
    pages: list[NavPage] = field(default_factory=list)
    sections: list["NavSection"] = field(default_factory=list)


def load_section(title: str, value: list, parent_folder: str | None = None, depth: int = 1) -> NavSection:
    if depth > 2:
        fail(TOML_PATH, f"nav section {title!r} nests more than one level deep")
    if not value or not isinstance(value[0], str):
        fail(TOML_PATH, f"nav section {title!r} must start with its own index.md path")
    index_path = value[0]
    if not index_path.endswith("/index.md"):
        fail(TOML_PATH, f"nav section {title!r} first entry {index_path!r} is not an index.md")
    folder = index_path.rsplit("/", 1)[0]
    if parent_folder and not folder.startswith(parent_folder + "/"):
        fail(TOML_PATH, f"nav sub-section {title!r} folder {folder!r} is outside {parent_folder!r}")
    section = NavSection(title=title, folder=folder, index_path=index_path)
    for sub in value[1:]:
        if not isinstance(sub, dict) or len(sub) != 1:
            fail(TOML_PATH, f"nav section {title!r} has a malformed page entry: {sub!r}")
        (sub_title, sub_value), = sub.items()
        if isinstance(sub_value, list):
            section.sections.append(load_section(sub_title, sub_value, parent_folder=folder, depth=depth + 1))
            continue
        if not isinstance(sub_value, str):
            fail(TOML_PATH, f"nav section {title!r} has a malformed page entry: {sub!r}")
        if not sub_value.startswith(folder + "/"):
            fail(TOML_PATH, f"nav page {sub_value!r} is outside its section folder {folder!r}")
        section.pages.append(NavPage(title=sub_title, path=sub_value))
    return section


def load_nav() -> list[NavPage | NavSection]:
    with open(TOML_PATH, "rb") as f:
        data = tomllib.load(f)
    raw_nav = data["project"]["nav"]
    entries: list[NavPage | NavSection] = []
    for item in raw_nav:
        if not isinstance(item, dict) or len(item) != 1:
            fail(TOML_PATH, f"nav entry is not a single-key table: {item!r}")
        (title, value), = item.items()
        if isinstance(value, str):
            entries.append(NavPage(title=title, path=value))
            continue
        if not isinstance(value, list):
            fail(TOML_PATH, f"nav section {title!r} value is neither a path nor a list")
        entries.append(load_section(title, value))
    return entries


def validate_nav_covers_docs(entries: list[NavPage | NavSection]) -> None:
    referenced: set[str] = set()
    for e in entries:
        if isinstance(e, NavPage):
            referenced.add(e.path)
        else:
            for section in walk_sections(e):
                referenced.add(section.index_path)
                referenced.update(p.path for p in section.pages)

    on_disk = {
        str(p.relative_to(DOCS_DIR)).replace("\\", "/") for p in DOCS_DIR.rglob("*.md")
    }

    missing_files = sorted(referenced - on_disk)
    orphan_files = sorted(on_disk - referenced)
    problems = []
    if missing_files:
        problems.append("nav references missing files: " + ", ".join(missing_files))
    if orphan_files:
        problems.append("docs/ files not reachable from nav: " + ", ".join(orphan_files))
    if problems:
        fail(TOML_PATH, "; ".join(problems))


# --------------------------------------------------------------------------
# small text helpers


def plaintext(s: str) -> str:
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"\*\*([^*]*)\*\*", r"\1", s)
    s = re.sub(r"(?<!\*)\*([^*]*)\*(?!\*)", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    return s.strip()


# Fumadocs' own rehype-slug does not collapse adjacent hyphens the way
# mkdocs-material's heading-id slugify does (Python-Markdown's `toc`
# extension), so a heading like `## Watching a run: \`--events json\``
# gets two DIFFERENT auto ids between the two generators (colon removed,
# but the run of now-adjacent separators collapses in one and not the
# other). Any heading linked to by its implicit (non-`{#id}`) anchor
# elsewhere in docs/ -- or from the CLI's own `--help` output, which this
# script cannot see -- silently breaks on the divergent cases. Computing
# mkdocs' exact slug here and stamping it as an explicit id on every
# heading removes the whole class of mismatch instead of chasing each
# instance.
IDCOUNT_RE = re.compile(r"^(.*)_([0-9]+)$")


def mkdocs_slugify(text: str) -> str:
    value = unicodedata.normalize("NFKD", text)
    value = value.encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^\w\s-]", "", value).strip().lower()
    return re.sub(r"[-\s]+", "-", value)


def unique_heading_id(candidate: str, seen: set[str]) -> str:
    """Mirrors Python-Markdown toc's own dedup (`_1`, `_2`, ... suffixes)
    so two headings that slugify the same way on one page still match
    what mkdocs would have produced, instead of silently colliding."""
    id_ = candidate or "section"
    while id_ in seen:
        m = IDCOUNT_RE.match(id_)
        id_ = f"{m.group(1)}_{int(m.group(2)) + 1}" if m else f"{id_}_1"
    seen.add(id_)
    return id_



def yaml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def jsx_attr(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', "&quot;") + '"'


def escape_jsx_text(s: str) -> str:
    return s.replace("{", "&#123;").replace("<", "&lt;")


def render_callout_title(title: str) -> str:
    """`!!! warning "Keep the \\`--python\\` pin"` loses the whole point of
    the backticks if the title is just a quoted string -- `title="..."` is
    plain text, not markdown, so a plain string would show literal
    backticks. A title with no backticks stays a normal string attr; one
    with backticks becomes a JSX expression with real <code> children."""
    if "`" not in title:
        return f"title={jsx_attr(title)}"
    pieces = re.split(r"(`[^`]*`)", title)
    rendered = [
        f"<code>{escape_jsx_text(p[1:-1])}</code>" if p.startswith("`") and p.endswith("`") and len(p) >= 2
        else escape_jsx_text(p)
        for p in pieces
        if p
    ]
    return "title={<>" + "".join(rendered) + "</>}"


def resolve_link_target(target: str, path: Path) -> str:
    """mkdocs writes relative .md links computed from the SOURCE file tree;
    Fumadocs serves every page as its own pseudo-directory (next.config.mjs
    sets trailingSlash: true, matching the current site), so a page one
    level deep is one directory deeper at runtime than it is on disk --
    `guides/ssl.md`'s sibling link to `ssl-dns.md` needs an href of
    `{DOCS_ROUTE_PREFIX}/guides/ssl-dns`, not the naive relative `ssl-dns`,
    which would land under `guides/ssl/` instead of beside it. Resolving
    the source-tree path and emitting it as a DOCS_ROUTE_PREFIX-absolute
    href sidesteps that entirely: Fumadocs' Link component
    (fumadocs-core/link, wrapping next/link) applies basePath and the
    trailing slash itself."""
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", target) or target.startswith("mailto:"):
        return target
    if target.startswith("#"):
        return target
    base, _, anchor = target.partition("#")
    is_md = base.endswith(".md")
    stem = base[:-3] if is_md else base
    current_dir = str(path.relative_to(DOCS_DIR).parent)
    current_dir = "" if current_dir == "." else current_dir
    resolved = posixpath.normpath(posixpath.join(current_dir, stem))
    if is_md:
        if resolved == "index":
            resolved = ""
        elif resolved.endswith("/index"):
            resolved = resolved[: -len("/index")]
    else:
        # The only real case: reference/configuration/index.md linking at its own
        # generated *.example.toml files. write_output() copies those into
        # PUBLIC_DIR at the matching path so this href resolves.
        NON_MD_LINKS.append(f"{path.relative_to(DOCS_DIR)} -> {target}")
        ASSET_PATHS.add(resolved)
    href = f"{DOCS_ROUTE_PREFIX}/{resolved}" if resolved else DOCS_ROUTE_PREFIX
    href = href or "/"
    return href + ("#" + anchor if anchor else "")


def rewrite_links(text: str, path: Path) -> str:
    def repl(m: re.Match) -> str:
        label, target = m.group(1), m.group(2)
        return f"[{label}]({resolve_link_target(target, path)})"

    return re.sub(r"\[([^\]\n]+)\]\(([^)\n]+)\)", repl, text)


ICON_RE = re.compile(r":[\w.-]+:(?:\{[^}\n]*\})?\s*(?:&nbsp;)?\s*")


def strip_icons(text: str) -> str:
    def repl(m: re.Match) -> str:
        STATS["icons_dropped"] += 1
        return ""

    return ICON_RE.sub(repl, text)


AUTOLINK_RE = re.compile(r"<(https?://[^<>\s]+)>")


def escape_leaf_text(text: str, path: Path) -> str:
    """Make one line/paragraph of prose MDX-safe. MDX treats every bare '<'
    as the start of a JSX tag, not just the ones that look like placeholders,
    so a mkdocs/commonmark autolink (`<https://...>`) is turned into a real
    markdown link first, then any '<' still left over (a placeholder like
    <bench>, a bare range like <3.14 with no closing '>') is entity-escaped
    rather than pattern-matched, since MDX does not care whether a '>'
    follows."""
    spans: list[str] = []

    def stash(m: re.Match) -> str:
        spans.append(m.group(0))
        return f"\x00{len(spans) - 1}\x00"

    protected = re.sub(r"`[^`\n]*`", stash, text)
    protected = re.sub(r"<br\s*/?>", "<br/>", protected)
    protected = AUTOLINK_RE.sub(lambda m: f"[{m.group(1)}]({m.group(1)})", protected)
    protected = rewrite_links(protected, path)
    protected = strip_icons(protected)

    def esc_lt(m: re.Match) -> str:
        STATS["angle_escapes"] += 1
        return "&lt;"

    protected = re.sub(r"<(?!br/>)", esc_lt, protected)

    def restore(m: re.Match) -> str:
        return spans[int(m.group(1))]

    return re.sub(r"\x00(\d+)\x00", restore, protected)


# --------------------------------------------------------------------------
# block parsing (hand-rolled, not a general markdown parser: it only needs to
# recognise the handful of mkdocs-material constructs this corpus actually
# uses, and to fail loudly on anything it does not)

# mkdocs-material invents a couple of fence languages for presentation
# (`tree` for an ASCII directory diagram) that Shiki's bundled grammars do
# not know; Shiki hard-errors on an unknown language rather than falling
# back, so these are remapped to plain text. The title="..." meta that rides
# along on the same fence (e.g. reference/architecture.md's `tree title=...`)
# is untouched -- Fumadocs' own rehype-code reads that regardless of language.
FENCE_LANG_REMAP = {"tree": "text"}
FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})(\w+)?(.*)$")


def remap_fence_lang(line: str) -> str:
    m = FENCE_OPEN_RE.match(line)
    if not m or m.group(2) not in FENCE_LANG_REMAP:
        return line
    return m.group(1) + FENCE_LANG_REMAP[m.group(2)] + m.group(3)


HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
ADMONITION_RE = re.compile(r'^!!! (\w+)(?:\s+"(.*)")?\s*$')
TAB_RE = re.compile(r'^=== "(.+)"\s*$')
ORDERED_RE = re.compile(r"^(\d+)\.\s+(.*)$")
LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d+\.)\s+")

# The repeated "config-key entry" shape on reference pages (heading, then a
# contiguous run of **Label:** value lines, then prose): collapsed into one
# <PropertyMeta> component instead of stacked bold lines. Only labels this
# corpus is actually known to use are mapped; anything else immediately
# after a heading in that position is a label this script was never taught,
# and fails loudly naming the file rather than silently leaving stray bold
# text or guessing a prop.
PROPERTY_LABEL_RE = re.compile(r"^\*\*([A-Za-z][A-Za-z ]*):\*\*\s*(.*)$")
PROPERTY_LABEL_MAP = {
    "Default": "defaultValue",
    "Defaults": "defaultValue",
    "Type": "type",
    "File key": "fileKey",
}


def is_block_start(line: str) -> bool:
    s = line.strip()
    if s.startswith("```") or s.startswith("~~~"):
        return True
    if HEADING_RE.match(line):
        return True
    if s.startswith("<div") or s == "</div>":
        return True
    if ADMONITION_RE.match(line):
        return True
    if TAB_RE.match(line):
        return True
    if LIST_MARKER_RE.match(line):
        return True
    if s.startswith("|"):
        return True
    return False


def strip_passthrough_divs(lines: list[str]) -> list[str]:
    """Drop the wrapper tags of `<div class="grid" markdown>` (a pure CSS
    side-by-side layout for admonitions) and `<div class="annotate"
    markdown>` (mkdocs-material's hover code-annotation feature, which has no
    Fumadocs equivalent); keep their inner content so it parses normally.
    `<div class="grid cards" markdown>` is left completely untouched here --
    the block parser below handles it as its own construct."""
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        s = lines[i].strip()
        if s == '<div class="grid cards" markdown>':
            depth = 1
            out.append(lines[i])
            i += 1
            while i < n and depth > 0:
                t = lines[i].strip()
                if t.startswith("<div"):
                    depth += 1
                elif t == "</div>":
                    depth -= 1
                out.append(lines[i])
                i += 1
            continue
        if s in ('<div class="grid" markdown>', '<div class="annotate" markdown>'):
            STATS["plain_grid_divs_dropped" if "grid" in s else "annotate_divs_dropped"] += 1
            depth = 1
            i += 1
            while i < n and depth > 0:
                t = lines[i].strip()
                if t.startswith("<div"):
                    depth += 1
                    out.append(lines[i])
                elif t == "</div>":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        continue
                    out.append(lines[i])
                else:
                    out.append(lines[i])
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return out


def collect_indented_block(lines: list[str], i: int, indent: int) -> tuple[list[str], int]:
    """Grab everything indented by >= `indent` spaces, including blank lines
    that are followed by more indented content (mkdocs' admonition/tab body
    rule), and dedent it by exactly `indent`."""
    n = len(lines)
    raw: list[str] = []
    while i < n:
        line = lines[i]
        if line.strip() == "":
            j = i
            while j < n and lines[j].strip() == "":
                j += 1
            if j < n and lines[j].startswith(" " * indent):
                raw.extend(lines[i:j])
                i = j
                continue
            break
        if line.startswith(" " * indent):
            raw.append(line)
            i += 1
            continue
        break
    dedented = [("" if ln.strip() == "" else ln[indent:]) for ln in raw]
    while dedented and dedented[-1] == "":
        dedented.pop()
    return dedented, i


def parse_blocks(lines: list[str], path: Path, allow_steps: bool = True) -> list[dict]:
    blocks: list[dict] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if line.strip() == "":
            i += 1
            continue

        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence_char = stripped[0]
            fence_lines = [line]
            i += 1
            closed = False
            while i < n:
                fence_lines.append(lines[i])
                if lines[i].strip() == fence_char * 3 or re.match(rf"^\{fence_char}{{3,}}\s*$", lines[i].strip()):
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                fail(path, f"unterminated code fence starting {line!r}")
            # A ```component fence carries JSX for a React component registered in
            # components/mdx.tsx. It is the only passthrough: markdown has no
            # syntax for an interactive element, and the old site renders the
            # fence as a plain code block rather than silently dropping it.
            if stripped[3:].strip() == "component":
                STATS["components"] += 1
                blocks.append({"type": "component", "lines": fence_lines[1:-1]})
                continue
            fence_lines[0] = remap_fence_lang(fence_lines[0])
            blocks.append({"type": "fence", "lines": fence_lines})
            continue

        m = HEADING_RE.match(line)
        if m:
            blocks.append({"type": "heading", "level": len(m.group(1)), "raw": m.group(2)})
            i += 1
            continue

        if stripped == '<div class="grid cards" markdown>':
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                t = lines[j].strip()
                if t.startswith("<div"):
                    depth += 1
                elif t == "</div>":
                    depth -= 1
                j += 1
            if depth != 0:
                fail(path, 'unterminated <div class="grid cards">')
            blocks.append({"type": "cards", "cards": parse_card_grid(lines[i + 1 : j - 1], path)})
            i = j
            continue

        m = ADMONITION_RE.match(line)
        if m:
            kind, title = m.group(1), m.group(2)
            if kind not in ADMONITION_TYPE:
                fail(path, f"unknown admonition kind {kind!r} (line: {line!r})")
            body, i2 = collect_indented_block(lines, i + 1, 4)
            STATS["callouts"] += 1
            blocks.append(
                {
                    "type": "callout",
                    "callout_type": ADMONITION_TYPE[kind],
                    "title": title,
                    "body": parse_blocks(body, path, allow_steps),
                }
            )
            i = i2
            continue

        if TAB_RE.match(line):
            tabs = []
            while i < n:
                m2 = TAB_RE.match(lines[i])
                if not m2:
                    break
                label = m2.group(1)
                body, i2 = collect_indented_block(lines, i + 1, 4)
                tabs.append((label, parse_blocks(body, path, allow_steps)))
                i = i2
                while i < n and lines[i].strip() == "":
                    i += 1
            if not tabs:
                fail(path, "tab block matched but produced no tabs")
            STATS["tab_groups"] += 1
            blocks.append({"type": "tabs", "tabs": tabs})
            continue

        m = ORDERED_RE.match(line)
        if m and allow_steps and int(m.group(1)) == 1:
            items, i2 = parse_ordered_list(lines, i, path)
            if 2 <= len(items) <= 8 and any(item_has_child_block(it, path) for it in items):
                STATS["steps_groups"] += 1
                STEPS_PAGES.append(f"{path.relative_to(DOCS_DIR)} ({len(items)} items)")
                blocks.append({"type": "steps", "items": items})
            else:
                blocks.append({"type": "ordered_list", "items": items})
            i = i2
            continue

        if LIST_MARKER_RE.match(line):
            items, i2 = parse_plain_list(lines, i, path)
            blocks.append({"type": "list", "items": items})
            i = i2
            continue

        if stripped.startswith("|"):
            tbl = []
            while i < n and lines[i].strip().startswith("|"):
                tbl.append(lines[i])
                i += 1
            blocks.append({"type": "table", "lines": tbl})
            continue

        if (
            blocks
            and blocks[-1]["type"] == "heading"
            and (m := PROPERTY_LABEL_RE.match(stripped))
            and m.group(1) in PROPERTY_LABEL_MAP
        ):
            props: dict[str, str] = {}
            while i < n:
                m2 = PROPERTY_LABEL_RE.match(lines[i].rstrip())
                if not m2:
                    break
                label, value = m2.group(1), m2.group(2).strip()
                if label not in PROPERTY_LABEL_MAP:
                    fail(
                        path,
                        f"unrecognized property-meta label {label!r} right after heading "
                        f"{blocks[-1]['raw']!r} -- teach docs_to_mdx.py PROPERTY_LABEL_MAP "
                        "or confirm it belongs in prose instead",
                    )
                prop = PROPERTY_LABEL_MAP[label]
                if prop in props:
                    fail(path, f"duplicate {label!r} label in one property-meta block (heading: {blocks[-1]['raw']!r})")
                props[prop] = value
                i += 1
            STATS["property_meta"] += 1
            rel = str(path.relative_to(DOCS_DIR))
            PROPERTY_META_PAGES[rel] = PROPERTY_META_PAGES.get(rel, 0) + 1
            blocks.append({"type": "property_meta", "props": props})
            continue

        para = [line]
        i += 1
        while i < n and lines[i].strip() != "" and not is_block_start(lines[i]):
            para.append(lines[i])
            i += 1
        blocks.append({"type": "paragraph", "lines": para})
    return blocks


def parse_ordered_list(lines: list[str], i: int, path: Path) -> tuple[list[list[str]], int]:
    n = len(lines)
    items: list[list[str]] = []
    expected = 1
    while i < n:
        while i < n and lines[i].strip() == "":
            i += 1
        if i >= n:
            break
        m = ORDERED_RE.match(lines[i])
        if not m or int(m.group(1)) != expected:
            break
        first_text = m.group(2)
        min_indent = len(m.group(1)) + 2
        i += 1
        j = i
        while j < n and lines[j].strip() == "":
            j += 1
        content_indent = min_indent
        if j < n and lines[j].startswith(" " * min_indent):
            content_indent = len(lines[j]) - len(lines[j].lstrip(" "))
        cont, i = collect_indented_block(lines, i, content_indent)
        items.append([first_text] + cont)
        expected += 1
    if not items:
        fail(path, "ordered list matched but produced no items")
    return items, i


def item_has_child_block(item_lines: list[str], path: Path) -> bool:
    """An item that is just its opening line (even wrapped across several
    lazily-indented lines with no blank line) is a fact in a legend, not a
    step; one is only a step when it has real block-level content of its
    own -- a second paragraph, a fence, or a sub-list after a blank line."""
    return len(parse_blocks(item_lines, path, allow_steps=False)) > 1


def parse_plain_list(lines: list[str], i: int, path: Path) -> tuple[list[list[str]], int]:
    n = len(lines)
    items: list[list[str]] = []
    while i < n and LIST_MARKER_RE.match(lines[i]):
        item = [lines[i]]
        i += 1
        while i < n and lines[i].strip() != "" and not is_block_start(lines[i]):
            item.append(lines[i])
            i += 1
        items.append(item)
        while i < n and lines[i].strip() == "":
            j = i
            while j < n and lines[j].strip() == "":
                j += 1
            if j < n and LIST_MARKER_RE.match(lines[j]):
                i = j
                break
            break
    return items, i


def parse_card_grid(body: list[str], path: Path) -> list[tuple[str, str, list[dict]]]:
    cards: list[tuple[str, str, list[dict]]] = []
    i, n = 0, len(body)
    bullet_re = re.compile(r"^-\s+(.*)$")
    label_re = re.compile(r"^\*\*\[(.+?)\]\((.+?)\)\*\*\s*$")
    while i < n:
        if body[i].strip() == "":
            i += 1
            continue
        m = bullet_re.match(body[i])
        if not m:
            fail(path, f"card grid: expected a '-   ' item, got {body[i]!r}")
        rest = ICON_RE.sub("", m.group(1))
        STATS["icons_dropped"] += 1 if rest != m.group(1) else 0
        lm = label_re.match(rest)
        if not lm:
            fail(path, f"card grid: could not parse label/link from {m.group(1)!r}")
        label, href = lm.group(1), resolve_link_target(lm.group(2), path)
        i += 1
        block, i = collect_indented_block(body, i, 4)
        while block and block[0] == "":
            block.pop(0)
        if not block or block[0] != "---":
            fail(path, f"card grid: item {label!r} is missing its '---' separator")
        desc = block[1:]
        while desc and desc[0] == "":
            desc.pop(0)
        cards.append((label, href, parse_blocks(desc, path)))
        STATS["cards"] += 1
    STATS["card_grids"] += 1
    return cards


# --------------------------------------------------------------------------
# rendering


def render_heading(raw: str, path: Path) -> str:
    m = re.search(r"\s*\{#([a-zA-Z0-9_-]+)\}\s*$", raw)
    if m:
        anchor, text = m.group(1), raw[: m.start()]
        HEADING_IDS.add(anchor)
        STATS["anchors"] += 1
    else:
        anchor, text = unique_heading_id(mkdocs_slugify(plaintext(raw)), HEADING_IDS), raw
    text = escape_leaf_text(text, path)
    return f"{text} [#{anchor}]"


def render_blocks(blocks: list[dict], path: Path) -> list[str]:
    out: list[str] = []
    for b in blocks:
        if out:
            out.append("")
        t = b["type"]
        if t == "fence":
            out.extend(b["lines"])
        elif t == "heading":
            out.append("#" * b["level"] + " " + render_heading(b["raw"], path))
        elif t == "paragraph":
            out.extend(escape_leaf_text(ln, path) for ln in b["lines"])
        elif t == "table":
            out.extend(escape_leaf_text(ln, path) for ln in b["lines"])
        elif t == "list":
            for item in b["items"]:
                out.extend(escape_leaf_text(ln, path) for ln in item)
        elif t == "callout":
            attrs = f" {render_callout_title(b['title'])}" if b["title"] else ""
            out.append(f'<Callout type="{b["callout_type"]}"{attrs}>')
            out.append("")
            out.extend(render_blocks(b["body"], path))
            out.append("")
            out.append("</Callout>")
        elif t == "tabs":
            labels = [lbl for lbl, _ in b["tabs"]]
            group_id = page_slug(path) + "-tabs"
            out.append(f'<Tabs items={{{json.dumps(labels)}}} groupId="{group_id}" persist>')
            for label, body in b["tabs"]:
                out.append("")
                out.append(f"<Tab value={jsx_attr(label)}>")
                out.append("")
                out.extend(render_blocks(body, path))
                out.append("")
                out.append("</Tab>")
            out.append("")
            out.append("</Tabs>")
        elif t == "cards":
            out.append("<Cards>")
            for label, href, desc_blocks in b["cards"]:
                out.append("")
                out.append(f"<Card title={jsx_attr(label)} href={jsx_attr(href)}>")
                if desc_blocks:
                    out.append("")
                    out.extend(render_blocks(desc_blocks, path))
                    out.append("")
                out.append("</Card>")
            out.append("")
            out.append("</Cards>")
        elif t == "component":
            out.extend(b["lines"])
        elif t == "steps":
            out.append("<Steps>")
            for item in b["items"]:
                out.append("")
                out.append("<Step>")
                out.append("")
                out.extend(render_blocks(parse_blocks(item, path, allow_steps=False), path))
                out.append("")
                out.append("</Step>")
            out.append("")
            out.append("</Steps>")
        elif t == "heading_steps":
            out.append("<Steps>")
            for step_blocks in b["steps"]:
                out.append("")
                out.append("<Step>")
                out.append("")
                out.extend(render_blocks(step_blocks, path))
                out.append("")
                out.append("</Step>")
            out.append("")
            out.append("</Steps>")
        elif t == "ordered_list":
            for idx, item in enumerate(b["items"], start=1):
                if idx > 1:
                    out.append("")
                out.extend(render_ordered_item(idx, item, path))
        elif t == "property_meta":
            prop_order = ("defaultValue", "type", "fileKey", "env")
            attrs = " ".join(
                f"{prop}={jsx_attr(b['props'][prop])}" for prop in prop_order if prop in b["props"]
            )
            out.append(f"<PropertyMeta {attrs} />")
        else:
            fail(path, f"unhandled block type {t!r}")
    return out


def render_ordered_item(number: int, item_lines: list[str], path: Path) -> list[str]:
    """Render one item of an ordered list that stayed plain markdown (did
    not qualify for Steps), preserving any nested fence/paragraph/sub-list
    by indenting every rendered line after the first to the marker width."""
    marker = f"{number}. "
    rendered = render_blocks(parse_blocks(item_lines, path, allow_steps=False), path)
    out = [marker + rendered[0]] if rendered else [marker.rstrip()]
    for ln in rendered[1:]:
        out.append(" " * len(marker) + ln if ln else "")
    return out
    return out


DESCRIPTION_EMOJI_RE = re.compile(r"^[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")


def _description_candidates(raw_text: str) -> list[str]:
    """Every `.`/`!`/`?`-terminated sentence in the paragraph, in order; if
    none exists (a line that only ends in ':', introducing a table or list)
    the whole text is still offered as one candidate so it can be rejected
    by `_is_good_description` instead of being returned unfiltered."""
    sentences = [m.group(1) for m in re.finditer(r"(.{1,400}?[.!?])(?:\s|$)", raw_text)]
    return sentences or [raw_text]


def _is_good_description(raw_candidate: str) -> bool:
    """A description surfaces in prev/next cards, OG tags, search results and
    llms.txt, so a bad pick travels everywhere.

    Rejected: an icon-led line (a callout fragment, not a summary) and anything
    under three words. Bold at the start is NOT rejected: our pages open with
    `**fmx bake** builds an image pair...`, which is the ideal description,
    while a real bold LABEL ends in a colon and is caught by the trim below.
    """
    s = plaintext(_trim_at_colon(raw_candidate)).strip()
    if not s or DESCRIPTION_EMOJI_RE.match(s):
        return False
    return len(s.split()) >= 3


def _trim_at_colon(raw_candidate: str) -> str:
    """A sentence introducing a list ends in a colon, and the clause before it
    is usually the summary we want: "stores settings in TOML files at two
    scopes:" describes the page, where the next sentence down the page does not.
    Trim it when what remains still says something; otherwise leave it to fail.
    """
    s = raw_candidate.strip()
    if not s.endswith(":"):
        return s
    trimmed = s[:-1].strip()
    return trimmed if len(plaintext(trimmed).split()) >= 5 else s


def extract_description(blocks: list[dict], path: Path) -> str:
    for b in blocks:
        if b["type"] != "paragraph":
            continue
        raw_text = " ".join(ln.strip() for ln in b["lines"])
        for candidate in _description_candidates(raw_text):
            if _is_good_description(candidate):
                return plaintext(_trim_at_colon(candidate)).strip()
    fail(
        path,
        "no paragraph produced a usable frontmatter description -- every "
        "candidate sentence was colon-terminated, led with an emoji/bold "
        "label, or too short",
    )


def page_slug(path: Path) -> str:
    rel = path.relative_to(DOCS_DIR).with_suffix("")
    return str(rel).replace("/", "-").replace("\\", "-")


def strip_existing_frontmatter(lines: list[str]) -> tuple[list[str], list[str]]:
    if not lines or lines[0].strip() != "---":
        return lines, []
    for end in range(1, len(lines)):
        if lines[end].strip() == "---":
            return lines[end + 1 :], lines[1:end]
    return lines, []


def extract_title_and_body(path: Path) -> tuple[str, list[str]]:
    """Strip any leading mkdocs frontmatter and the H1, returning the plain
    title text and the remaining body lines."""
    lines = path.read_text(encoding="utf-8").split("\n")
    lines, dropped_fm = strip_existing_frontmatter(lines)
    if dropped_fm:
        STATS["frontmatter_dropped"] += 1

    while lines and lines[0].strip() == "":
        lines.pop(0)
    m = HEADING_RE.match(lines[0]) if lines else None
    if not m or len(m.group(1)) != 1:
        fail(path, "page does not start with a single H1 heading")
    return plaintext(m.group(2)), lines[1:]


NUMBERED_HEADING_RE = re.compile(r"^(\d+)\.\s+(.*)$")

# An enumeration of differences, not a procedure: its numbered headings describe
# dev versus prod side by side, so step chrome would promise an order it has none of.
NOT_A_WALKTHROUGH = {"concepts/environments.md"}


def group_heading_steps(blocks: list[dict], path: Path) -> list[dict]:
    """A run of sibling headings numbered from 1 is a procedure written the only
    way mkdocs allowed; Fumadocs has Steps. Three is the floor: two numbered
    headings are as often a pair of alternatives as a sequence."""
    if str(path.relative_to(DOCS_DIR)) in NOT_A_WALKTHROUGH:
        return blocks

    out: list[dict] = []
    i = 0
    while i < len(blocks):
        b = blocks[i]
        m = NUMBERED_HEADING_RE.match(b["raw"]) if b["type"] == "heading" else None
        if not m or m.group(1) != "1":
            out.append(b)
            i += 1
            continue

        level = b["level"]
        steps: list[list[dict]] = []
        expected = 1
        j = i
        while j < len(blocks):
            hb = blocks[j]
            hm = NUMBERED_HEADING_RE.match(hb["raw"]) if hb["type"] == "heading" else None
            if not hm or hb["level"] != level or int(hm.group(1)) != expected:
                break
            # The step title drops the "1." mkdocs needed, but its id must not: the
            # live site serves `#1-prepare-the-server`, and once this output becomes
            # the source there is no converter left to repair a dead deep link.
            if re.search(r"\{#[a-zA-Z0-9_-]+\}\s*$", hb["raw"]):
                step_heading = dict(hb, raw=NUMBERED_HEADING_RE.sub(r"\2", hb["raw"], count=1))
            else:
                kept = mkdocs_slugify(plaintext(hb["raw"]))
                step_heading = dict(hb, raw=f"{hm.group(2)} {{#{kept}}}")
            body = [step_heading]
            j += 1
            while j < len(blocks):
                nxt = blocks[j]
                if nxt["type"] == "heading" and nxt["level"] <= level:
                    break
                body.append(nxt)
                j += 1
            steps.append(body)
            expected += 1

        if len(steps) >= 3:
            STATS["heading_steps"] += 1
            STEPS_PAGES.append(f"{path.relative_to(DOCS_DIR)} ({len(steps)} numbered headings)")
            out.append({"type": "heading_steps", "steps": steps})
            i = j
        else:
            out.append(b)
            i += 1
    return out


def convert_page(path: Path, title: str, lines: list[str]) -> str:
    HEADING_IDS.clear()
    lines = strip_passthrough_divs(lines)
    blocks = group_heading_steps(parse_blocks(lines, path), path)
    description = extract_description(blocks, path)
    body = render_blocks(blocks, path)

    frontmatter = f"---\ntitle: {yaml_str(title)}\ndescription: {yaml_str(description)}\n---\n"
    return frontmatter + "\n" + "\n".join(body) + "\n"


# --------------------------------------------------------------------------
# meta.json / page tree


def nav_entry_pages_item(entry: NavPage) -> str:
    """Fumadocs' meta.json has no syntax for "same page, different sidebar
    label": `[Text](url)` is its Link type, a navigation entry that is NOT
    bound to the target's own page data. Four nav entries used to carry a
    shorter title than their page's real H1 and got routed through that
    syntax -- which left their breadcrumb a plain label and broke prev/next
    for them and their neighbours, because Link nodes don't resolve like a
    real page in the tree. `page.data.title` (the H1) is read everywhere
    on the site (sidebar, breadcrumb, OG, prev/next), so the bare slug,
    deferring to that title, is the only form that stays consistent;
    `entry.title` is parsed from zensical.toml's own nav labels but has no
    remaining reader here.
    """
    return Path(entry.path).stem


def walk_sections(section: NavSection) -> list[NavSection]:
    out = [section]
    for sub in section.sections:
        out.extend(walk_sections(sub))
    return out


def write_section(section: NavSection) -> None:
    write_mdx(section.index_path)
    pages = []
    for p in section.pages:
        write_mdx(p.path)
        pages.append(nav_entry_pages_item(p))
    for sub in section.sections:
        write_section(sub)
        # A nested folder is listed by its folder NAME in the parent's meta, the
        # same way the root lists a section: Fumadocs then reads that folder's
        # own meta.json for its title and order.
        pages.append(sub.folder.rsplit("/", 1)[-1])
    (OUT_DIR / section.folder).mkdir(parents=True, exist_ok=True)
    write_json(OUT_DIR / section.folder / "meta.json", {"title": section.title, "pages": pages})


def write_output(entries: list[NavPage | NavSection]) -> None:
    if OUT_DIR.exists():
        shutil.rmtree(OUT_DIR)
    OUT_DIR.mkdir(parents=True)

    root_pages: list[str] = []
    for e in entries:
        if isinstance(e, NavPage):
            write_mdx(e.path)
            root_pages.append(nav_entry_pages_item(e))
        else:
            write_section(e)
            # The folder must also be listed in the ROOT meta, or Fumadocs renders a sidebar
            # of loose root pages with every section missing, and prev/next empties out for
            # every page inside one.
            root_pages.append(e.folder)

    write_json(OUT_DIR / "meta.json", {"pages": root_pages})
    copy_linked_assets()


def copy_linked_assets() -> None:
    """A link docs/**/*.md points at a non-.md file, not a page this script
    converts -- the only real case is reference/configuration/index.md's two
    generated *.example.toml files. The MDX href already resolves to
    {DOCS_ROUTE_PREFIX}/<path>; mirror the actual file to PUBLIC_DIR/<path>
    so Next serves it there, with basePath and the trailing slash applied
    the same way as any other page. PUBLIC_DIR can be the whole shared
    website/public (DOCS_ROUTE_PREFIX == ""), so this never wipes the
    directory wholesale -- it writes only the files it knows about, and
    tracks them in ASSET_MANIFEST so a later run (or a DOCS_ROUTE_PREFIX
    change that moves PUBLIC_DIR) can remove exactly what a previous run
    left behind, nothing a sibling tool put there."""
    written: list[str] = []
    for rel in sorted(ASSET_PATHS):
        src = DOCS_DIR / rel
        if not src.is_file():
            fail(src, "linked asset does not exist in docs/")
        dest = PUBLIC_DIR / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        written.append(str(dest.relative_to(PUBLIC_ROOT)))

    previous = json.loads(ASSET_MANIFEST.read_text()) if ASSET_MANIFEST.exists() else []
    for rel in previous:
        if rel in written:
            continue
        stale = PUBLIC_ROOT / rel
        if stale.is_file():
            stale.unlink()
        parent = stale.parent
        while parent != PUBLIC_ROOT and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent

    if written:
        ASSET_MANIFEST.parent.mkdir(parents=True, exist_ok=True)
        ASSET_MANIFEST.write_text(json.dumps(sorted(written), indent=2) + "\n")
    elif ASSET_MANIFEST.exists():
        ASSET_MANIFEST.unlink()


def write_mdx(rel_path: str) -> str:
    src = DOCS_DIR / rel_path
    title, lines = extract_title_and_body(src)
    mdx = convert_page(src, title, lines)
    dest = OUT_DIR / Path(rel_path).with_suffix(".mdx")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(mdx, encoding="utf-8")
    STATS["pages"] += 1
    return title


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    entries = load_nav()
    validate_nav_covers_docs(entries)

    try:
        write_output(entries)
    except ConversionError as exc:
        print(f"docs_to_mdx: {exc}", file=sys.stderr)
        return 1

    print(f"converted {STATS['pages']} pages")
    print(
        f"callouts={STATS['callouts']} tab_groups={STATS['tab_groups']} "
        f"card_grids={STATS['card_grids']} cards={STATS['cards']} "
        f"steps_groups={STATS['steps_groups']} property_meta={STATS['property_meta']} anchors={STATS['anchors']}"
    )
    print(
        f"dropped: icons={STATS['icons_dropped']} plain-grid-divs={STATS['plain_grid_divs_dropped']} "
        f"annotate-divs={STATS['annotate_divs_dropped']} frontmatter-blocks={STATS['frontmatter_dropped']}"
    )
    print(f"angle-bracket placeholders escaped: {STATS['angle_escapes']}")
    if STEPS_PAGES:
        print("Steps emitted on:")
        for s in STEPS_PAGES:
            print(f"  {s}")
    if PROPERTY_META_PAGES:
        print("PropertyMeta entries converted:")
        for rel, count in sorted(PROPERTY_META_PAGES.items()):
            print(f"  {rel}: {count}")
    if NON_MD_LINKS:
        print(f"non-.md links (asset copied to {PUBLIC_DIR}, href resolved):")
        for s in NON_MD_LINKS:
            print(f"  {s}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
