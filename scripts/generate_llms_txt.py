#!/usr/bin/env python3
"""Generate `docs/llms.txt` and `docs/llms-full.txt` from the Fumadocs `meta.json` tree
under `docs/`.

Run via `just llms-txt` (depends on `docs-gen` so `docs/lookup/commands/` is up to date first).
Both outputs are gitignored (see `.gitignore`): generated build output, not hand-edited and
not committed, regenerated before every docs build (`.github/workflows/docs-next.yml`) the
same way `website/.next`/`website/out` are. They live under `docs/`, not `website/`, because
`website/` copies `docs/` byte-for-byte into its own content root
(`website/scripts/sync-content.mjs`) -- Next refuses to load a page outside its own root --
and its two routes read these two files straight off disk rather than deriving them from the
page tree Fumadocs builds for the UI (see `website/app/llms.txt/route.ts` and
`website/app/llms-full.txt/route.ts`, and `website/lib/source.ts`'s `docsLlms`, which exists
and is unused for exactly that reason).

Why walk `meta.json` instead of globbing `docs/`: it is the one place a page's section and
human title are already recorded (a folder's own `title` key), and it is the single list of
pages actually reachable from the sidebar -- an orphaned `.mdx` file with no `meta.json` entry
anywhere is not linked from anywhere and should not show up here either.

Resolution mirrors what Fumadocs does when it reads the same files for the real sidebar: a
non-root folder's own `index.mdx` is its landing page and is never listed in its own `pages`
array (see `docs/start/meta.json`, which lists `install-fmx`/`first-bench`/`deploy-to-a-server`
but not `index`); a bare name is a sibling `.mdx` file unless a same-named subfolder with its
own `meta.json` exists (`docs/lookup/meta.json`'s `commands` and `configuration` entries), in
which case Fumadocs nests it as its own collapsible section in the sidebar. This script
flattens that nesting into the parent's list instead of giving it a second heading, the same
choice the old zensical-nav reader made for a nested `{title: [...]}` group -- the page order
this produces still matches a top-to-bottom reading of the sidebar, it just does not redraw
the sidebar's own group boundaries.

Titles and descriptions are frontmatter now (`title:`/`description:`), not the mkdocs-era
first-H1 / first-sentence-of-prose trick: the bake dropped the "# H1 as page title" convention
entirely, so e.g. `docs/lookup/commands/create.mdx` has no heading in its body at all, only
frontmatter. Every page under `docs/` carries both fields and nothing else is authoritative,
including the `llms.txt` header's own site name/description, which has no replacement for
website/next.config.mjs's `siteUrl` + `basePath` and is instead read from `docs/index.mdx` --
the home page's own frontmatter `title` already matches `website/lib/shared.ts`'s `appName`,
which is the signal that this, not a second hand-maintained string, is the right source.

MDX components in a page's body do not survive into `llms-full.txt` unflattened. A pure-layout
wrapper (`Cards`, `Tabs`, `Steps`/`Step`, `OptionList`, `ArgList`, `PropertyFooter`) is just a
grouping div in the rendered page, so its tags are dropped and its content is left in place. A
wrapper whose own attributes carry a fact the body text does not repeat (`Card`'s title/href,
`Callout`'s type/title, `Tab`'s value, `Option`'s flag/placeholder/default, `Arg`'s
name/required, `PropertyFooterItem`'s label) is replaced by one line surfacing that fact, with
its body text left untouched below it. `PropertyMeta` is self-closing with no body at all, so
its attributes ARE the content and become that line's entire text. `BranchCommand` is the one
case with nothing static to recover: it renders a live, client-fetched command picker, and the
actual command template lives only in `website/components/branch-command.tsx`, not in the MDX
source, so duplicating it here would drift the moment that file changes; it gets a placeholder
naming what the reader is missing and where to find the real thing instead. An unrecognised
component raises rather than guessing, since a future one could be either kind.
"""

from __future__ import annotations

import html
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
DOCS_DIR = ROOT / "docs"

# Mirrors `website/next.config.mjs`'s defaults (`siteUrl` + `basePath`), the real deploy
# target; `scripts/update_cli_docs.py`'s `DOCS_COMMAND_URL` is the same base with a
# `/lookup/commands/` suffix.
SITE_URL = "https://opensource.rtcamp.com/Frappe-Manager"


def strip_front_matter(text: str) -> str:
    """Drop a leading YAML front-matter block (`---\\n...\\n---\\n`); it is page metadata,
    never page content.
    """
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            after = text.find("\n", end + 1)
            return text[after + 1 :] if after != -1 else ""
    return text


_FRONTMATTER_FIELD = re.compile(r'^(title|description):\s*"(.*)"\s*$')


def read_frontmatter(path: Path) -> dict[str, str]:
    """A page's `title`/`description`, always a single quoted-string line each with nothing
    to unescape (checked across all 90 pages under `docs/` -- no embedded quotes, no folded
    or multi-line values).
    """
    text = path.read_text()
    if not text.startswith("---\n"):
        raise SystemExit(f"generate_llms_txt: {path} has no frontmatter block to read title/description from")
    end = text.find("\n---", 4)
    if end == -1:
        raise SystemExit(f"generate_llms_txt: {path} frontmatter block is never closed")
    fields = dict(m.groups() for line in text[4:end].splitlines() if (m := _FRONTMATTER_FIELD.match(line)))
    missing = {"title", "description"} - fields.keys()
    if missing:
        raise SystemExit(f"generate_llms_txt: {path} frontmatter is missing {sorted(missing)}")
    return fields


class Page:
    __slots__ = ("description", "relpath", "title")

    def __init__(self, relpath: str):
        self.relpath = relpath
        fm = read_frontmatter(DOCS_DIR / relpath)
        self.title = fm["title"]
        self.description = fm["description"]

    @property
    def path(self) -> Path:
        return DOCS_DIR / self.relpath


def load_meta(dirpath: Path) -> dict:
    meta_path = dirpath / "meta.json"
    if not meta_path.is_file():
        raise SystemExit(f"generate_llms_txt: {dirpath} has no meta.json")
    return json.loads(meta_path.read_text())


_SEPARATOR = re.compile(r"^---(?:\[[^\]]+])?.+---$|^---$")


def flatten_folder(dirpath: Path, meta: dict) -> list[Page]:
    """Every page under one `meta.json` folder, in sidebar order: the folder's own
    `index.mdx` first (every non-root folder in this tree has one), then each entry in its
    `pages` array -- a subfolder recurses straight into this same flat list, a bare name is a
    sibling page. A `---Title---` (or bare `---`) entry is a Fumadocs separator, a sidebar
    group heading with no page behind it, and is skipped: see docslint.py's identical regex.
    """
    pages: list[Page] = []
    index_path = dirpath / "index.mdx"
    if index_path.is_file():
        pages.append(Page(index_path.relative_to(DOCS_DIR).as_posix()))
    for name in meta.get("pages", []):
        if _SEPARATOR.match(name):
            continue
        sub_dir = dirpath / name
        sub_meta_path = sub_dir / "meta.json"
        if sub_dir.is_dir() and sub_meta_path.is_file():
            pages.extend(flatten_folder(sub_dir, json.loads(sub_meta_path.read_text())))
            continue
        page_path = dirpath / f"{name}.mdx"
        if not page_path.is_file():
            raise SystemExit(
                f"generate_llms_txt: {dirpath / 'meta.json'} names {name!r}, which is neither "
                f"{page_path} nor a folder with its own meta.json"
            )
        pages.append(Page(page_path.relative_to(DOCS_DIR).as_posix()))
    return pages


def sections() -> list[tuple[str, list[Page]]]:
    """Top-level `docs/meta.json` entries as (section title, pages). The root is the one
    folder Fumadocs does not give an implicit index page, so every entry here comes straight
    from its `pages` array: a bare page name (`index`, `faq`, `changelog`) is its own
    one-page section titled from that page's frontmatter, a folder name is a section titled
    from that folder's own `meta.json` and filled by `flatten_folder`.
    """
    root_meta = load_meta(DOCS_DIR)
    out: list[tuple[str, list[Page]]] = []
    for name in root_meta.get("pages", []):
        sub_dir = DOCS_DIR / name
        sub_meta_path = sub_dir / "meta.json"
        if sub_dir.is_dir() and sub_meta_path.is_file():
            sub_meta = json.loads(sub_meta_path.read_text())
            out.append((sub_meta["title"], flatten_folder(sub_dir, sub_meta)))
            continue
        page_path = DOCS_DIR / f"{name}.mdx"
        if not page_path.is_file():
            raise SystemExit(
                f"generate_llms_txt: docs/meta.json names {name!r}, which is neither "
                f"{page_path} nor a folder with its own meta.json"
            )
        page = Page(page_path.relative_to(DOCS_DIR).as_posix())
        out.append((page.title, [page]))
    return out


def page_url(relpath: str, site_url: str) -> str:
    p = Path(relpath)
    if p.name == "index.mdx":
        rel = p.parent.as_posix()
        rel = "" if rel == "." else rel + "/"
    else:
        rel = (p.parent / p.stem).as_posix() + "/"
        if rel.startswith("./"):
            rel = rel[2:]
    return site_url.rstrip("/") + "/" + rel


# ---- MDX component flattening for llms-full.txt --------------------------------------------
#
# Every tag these cover is checked (across all 90 pages) to always sit alone on its own line,
# so a line-based rewrite is exact: no component here ever shares a line with prose or another
# tag.

_TAG_LINE = re.compile(r"^(\s*)<(/?)([A-Z][A-Za-z0-9.]*)\b(.*?)(/?)>\s*$")

_TYPE_LABEL = {"info": "Note", "idea": "Tip", "warn": "Warning", "error": "Important"}


def _attr(attrs: str, name: str) -> str | None:
    """A JSX attribute's text value: either a plain quoted string, or (the one non-literal
    form actually used here, a `Callout` title carrying inline code) a JSX fragment
    `{<>...<code>X</code>...</>}`, with `<code>` flattened to backticks. Decodes the HTML
    entities authors used inside a quoted attribute (`&quot;`) either way.
    """
    m = re.search(rf"\b{name}=\{{<>(.*?)</>\}}", attrs)
    if m:
        return html.unescape(re.sub(r"</?code>", "`", m.group(1)))
    m = re.search(rf'\b{name}="([^"]*)"', attrs)
    return html.unescape(m.group(1)) if m else None


def _render_card(attrs: str) -> str:
    title, href = _attr(attrs, "title"), _attr(attrs, "href")
    return f"**{title}** ({href})" if href else f"**{title}**"


def _render_callout(attrs: str) -> str:
    label = _TYPE_LABEL.get(_attr(attrs, "type"), _attr(attrs, "type") or "Note")
    title = _attr(attrs, "title")
    return f"**[{label}] {title}**" if title else f"**[{label}]**"


def _render_tab(attrs: str) -> str:
    return f"**{_attr(attrs, 'value')}**"


def _render_option(attrs: str) -> str:
    head = f"`{_attr(attrs, 'flag')}`"
    placeholder = _attr(attrs, "placeholder")
    if placeholder:
        head += f" {placeholder}"
    default = _attr(attrs, "default")
    if default:
        head += f" (default: `{default}`)"
    return head


def _render_arg(attrs: str) -> str:
    head = f"`{_attr(attrs, 'name')}`"
    if re.search(r"\brequired\b(?!=)", attrs):
        head += " (required)"
    return head


def _render_property_footer_item(attrs: str) -> str:
    return f"**{_attr(attrs, 'label')}:**"


def _render_property_meta(attrs: str) -> str:
    fields = [("defaultValue", "Default"), ("type", "Type"), ("fileKey", "File key"), ("env", "Env")]
    parts = [f"{label}: {value}" for key, label in fields if (value := _attr(attrs, key))]
    if not parts:
        raise SystemExit(f"generate_llms_txt: <PropertyMeta {attrs.strip()}/> has none of its known attributes")
    return "(" + "; ".join(parts) + ")"


def _render_branch_command(attrs: str) -> str:
    method = _attr(attrs, "method")
    return (
        f"*(interactive branch picker for the {method!r} install method; renders a live, "
        "client-fetched command defaulting to the `develop` branch -- see "
        "website/components/branch-command.tsx, or the installation page itself, for the "
        "actual command)*"
    )


# Paired tags whose opening line is replaced by one label line (from attributes the body
# does not repeat) and whose closing line is dropped.
_LABELED = {
    "Card": _render_card,
    "Callout": _render_callout,
    "Tab": _render_tab,
    "Option": _render_option,
    "Arg": _render_arg,
    "PropertyFooterItem": _render_property_footer_item,
}
# Self-closing tags with no body at all: the attributes ARE the content.
_SELF_CLOSING = {
    "PropertyMeta": _render_property_meta,
    "BranchCommand": _render_branch_command,
}
# Pure layout: grouping wrappers with nothing in their own attributes worth keeping.
_LAYOUT_ONLY = {"Cards", "Tabs", "Steps", "Step", "OptionList", "ArgList", "PropertyFooter"}


def render_mdx_body(body: str, path: Path) -> str:
    out: list[str] = []
    for line in body.splitlines():
        m = _TAG_LINE.match(line)
        if not m:
            out.append(line)
            continue
        indent, closing, name, attrs, self_close = m.groups()
        if closing:
            if name in _LAYOUT_ONLY or name in _LABELED or name in _SELF_CLOSING:
                continue
            raise SystemExit(
                f"generate_llms_txt: {path} closes unrecognised component </{name}>; "
                "teach generate_llms_txt.py how to flatten it for llms-full.txt"
            )
        if name in _LAYOUT_ONLY:
            continue
        if name in _SELF_CLOSING:
            if not self_close:
                raise SystemExit(f"generate_llms_txt: {path} opens <{name}> with children; expected self-closing")
            out.append(indent + _SELF_CLOSING[name](attrs))
            continue
        if name in _LABELED:
            out.append(indent + _LABELED[name](attrs))
            continue
        raise SystemExit(
            f"generate_llms_txt: {path} uses unrecognised component <{name}>; "
            "teach generate_llms_txt.py how to flatten it for llms-full.txt"
        )
    return "\n".join(out)


def build_llms_txt(site: dict[str, str], secs: list[tuple[str, list[Page]]]) -> str:
    lines = [f"# {site['title']}", "", f"> {site['description']}", ""]
    for title, pages in secs:
        lines.append(f"## {title}")
        lines.append("")
        for page in pages:
            url = page_url(page.relpath, SITE_URL)
            lines.append(f"- [{page.title}]({url}): {page.description}")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def build_llms_full_txt(secs: list[tuple[str, list[Page]]]) -> str:
    blocks: list[str] = []
    for _, pages in secs:
        for page in pages:
            body = strip_front_matter(page.path.read_text()).strip("\n")
            body = render_mdx_body(body, page.path)
            blocks.append(f"# {page.title}\n\nSource: `docs/{page.relpath}`\n\n{body}")
    return "\n\n---\n\n".join(blocks) + "\n"


def main() -> int:
    site = read_frontmatter(DOCS_DIR / "index.mdx")
    secs = sections()

    (DOCS_DIR / "llms.txt").write_text(build_llms_txt(site, secs))
    (DOCS_DIR / "llms-full.txt").write_text(build_llms_full_txt(secs))

    total = sum(len(pages) for _, pages in secs)
    print(f"wrote docs/llms.txt and docs/llms-full.txt ({total} pages across {len(secs)} sections)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
