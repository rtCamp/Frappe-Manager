#!/usr/bin/env python3
"""Generate `docs/llms.txt` and `docs/llms-full.txt` from the `nav` in `zensical.toml`.

Run via `just llms-txt` (wired into `docs-build`/`docs-deploy`/`docs-release`, after
`docs-gen` so the generated `docs/commands/*.md` pages exist). Both outputs are build
output in the same sense `docs/commands/*.md` is: checked into the docs source tree,
because that tree -- not a prebuilt `site/` directory -- is what `mike`/zensical actually
builds and publishes (see `.github/workflows/pages.yml`). mkdocs/zensical copy every file
under `docs/` straight into the built site, so a plain top-level file here lands at the
site root with no nav entry of its own.

Why read the nav instead of globbing `docs/`: the nav is the single list of pages that
are actually part of the published site (an orphaned file under `docs/` with no nav entry
is not linked from anywhere and should not show up here either), and it is the one place
a page's section and human title are already recorded -- so reusing it, rather than
building a second list, is what keeps a removed or renamed page from leaving a stale
`llms.txt` entry behind.

Descriptions are never hand-written here either: each page's own first sentence of real
prose (skipping headings, code fences, tables and HTML wrapper lines) is pulled live from
the file, the same "read it from the source of truth" approach `docslint.py` uses for
flags and commands.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).parent.parent
DOCS_DIR = ROOT / "docs"
ZENSICAL_TOML = ROOT / "zensical.toml"

NavItem = str | dict[str, "NavItem | list[NavItem]"]


def load_project() -> dict:
    with ZENSICAL_TOML.open("rb") as f:
        return tomllib.load(f)["project"]


def strip_front_matter(text: str) -> str:
    """Drop a leading YAML front-matter block (`---\\n...\\n---\\n`); it is a directive to
    the renderer (e.g. `hide: [navigation]`), never page content.
    """
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            after = text.find("\n", end + 1)
            return text[after + 1 :] if after != -1 else ""
    return text


_HEADING = re.compile(r"^\s{0,3}#{1,6}\s")
_HTML_ONLY = re.compile(r"^\s*</?[a-zA-Z][^<>]*/?>\s*$")
_RULE = re.compile(r"^\s*[-*_]{3,}\s*$")
_LIST_ITEM = re.compile(r"^\s*([-*+]|\d+\.)\s")
_TABLE_ROW = re.compile(r"^\s*\|")
# mkdocs-material admonitions (`!!! note "title"`, `??? tip`, `???+ warning`) and tabbed
# content (`=== "uv"`): markup, not prose, even though neither is a heading/list/rule.
_ADMONITION = re.compile(r"^\s*(!!!|\?\?\?\+?)\s")
_TAB_MARKER = re.compile(r"^\s*={3,}\s")


def _is_prose(line: str) -> bool:
    return not (
        not line.strip()
        or _HEADING.match(line)
        or _HTML_ONLY.match(line)
        or _RULE.match(line)
        or _LIST_ITEM.match(line)
        or _TABLE_ROW.match(line)
        or _ADMONITION.match(line)
        or _TAB_MARKER.match(line)
    )


def first_paragraph(body: str) -> str:
    """The first run of consecutive prose lines anywhere in the page, skipping headings,
    code fences, HTML wrapper lines, table rows, horizontal rules and list items. Most
    pages have this directly under the H1; a page with no lead paragraph (e.g. one that
    jumps straight into sections, like the FAQ) still has a real first sentence somewhere,
    and that is what gets used rather than inventing one.
    """
    collected: list[str] = []
    in_fence = False
    for line in body.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            if collected:
                break
            continue
        if in_fence:
            continue
        if _is_prose(line):
            collected.append(line.strip())
        elif collected:
            break
    return " ".join(collected)


def first_sentence(paragraph: str) -> str:
    """The first sentence of `paragraph`, not splitting on a `.`/`!`/`?` inside an inline
    `` `code span` `` (periods in a code span are not sentence boundaries). Falls back to
    the whole paragraph when it has no terminal punctuation (e.g. a lead-in ending in `:`).
    """
    in_code = False
    for i, ch in enumerate(paragraph):
        if ch == "`":
            in_code = not in_code
        elif not in_code and ch in ".!?":
            nxt = paragraph[i + 1 : i + 2]
            if nxt == "" or nxt.isspace():
                return paragraph[: i + 1].strip()
    return paragraph.strip()


def describe(path: Path) -> str:
    text = strip_front_matter(path.read_text())
    para = first_paragraph(text)
    if not para:
        raise SystemExit(f"generate_llms_txt: {path} has no prose paragraph to describe it with")
    return first_sentence(para)


def title_from_h1(path: Path) -> str:
    text = strip_front_matter(path.read_text())
    for line in text.splitlines():
        m = re.match(r"^#\s+(.+?)\s*$", line)
        if m:
            return m.group(1)
    raise SystemExit(f"generate_llms_txt: {path} has no H1 to take a title from")


class Page:
    __slots__ = ("title", "relpath")

    def __init__(self, title: str, relpath: str):
        self.title = title
        self.relpath = relpath

    @property
    def path(self) -> Path:
        return DOCS_DIR / self.relpath


def leaves(item: "NavItem | list[NavItem]") -> list[Page]:
    """Flatten one nav value into its leaf pages, in nav order. A bare string is a page
    with no explicit title (always an untitled section-index page in this nav; its title
    comes from the page's own H1). A single-key dict is `{title: path}` or `{title: [..]}`;
    the latter recurses so a sub-section nested arbitrarily deep still surfaces every page.
    """
    if isinstance(item, str):
        return [Page(title_from_h1(DOCS_DIR / item), item)]
    if isinstance(item, dict):
        ((title, value),) = item.items()
        if isinstance(value, str):
            return [Page(title, value)]
        out: list[Page] = []
        for sub in value:
            out.extend(leaves(sub))
        return out
    if isinstance(item, list):
        out = []
        for sub in item:
            out.extend(leaves(sub))
        return out
    raise SystemExit(f"generate_llms_txt: unrecognised nav entry: {item!r}")


def sections(nav: list[dict]) -> list[tuple[str, list[Page]]]:
    """Top-level nav entries, each `{title: path_or_list}`, as (section title, pages)."""
    out: list[tuple[str, list[Page]]] = []
    for entry in nav:
        ((title, value),) = entry.items()
        out.append((title, leaves(value)))
    return out


def check_files_exist(secs: list[tuple[str, list[Page]]]) -> None:
    missing = [p.relpath for _, pages in secs for p in pages if not p.path.is_file()]
    if missing:
        lines = "\n".join(f"  docs/{m}" for m in missing)
        raise SystemExit(f"generate_llms_txt: nav names {len(missing)} file(s) that do not exist:\n{lines}")


def page_url(relpath: str, site_url: str) -> str:
    p = Path(relpath)
    if p.name == "index.md":
        rel = p.parent.as_posix()
        rel = "" if rel == "." else rel + "/"
    else:
        rel = (p.parent / p.stem).as_posix() + "/"
        if rel.startswith("./"):
            rel = rel[2:]
    return site_url.rstrip("/") + "/" + rel


def build_llms_txt(project: dict, secs: list[tuple[str, list[Page]]]) -> str:
    site_url = project["site_url"]
    lines = [f"# {project['site_name']}", "", f"> {project['site_description']}", ""]
    for title, pages in secs:
        lines.append(f"## {title}")
        lines.append("")
        for page in pages:
            url = page_url(page.relpath, site_url)
            lines.append(f"- [{page.title}]({url}): {describe(page.path)}")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def build_llms_full_txt(secs: list[tuple[str, list[Page]]]) -> str:
    blocks: list[str] = []
    for _, pages in secs:
        for page in pages:
            body = strip_front_matter(page.path.read_text()).strip("\n")
            blocks.append(f"# {page.title}\n\nSource: `docs/{page.relpath}`\n\n{body}")
    return "\n\n---\n\n".join(blocks) + "\n"


def main() -> int:
    project = load_project()
    secs = sections(project["nav"])
    check_files_exist(secs)

    (DOCS_DIR / "llms.txt").write_text(build_llms_txt(project, secs))
    (DOCS_DIR / "llms-full.txt").write_text(build_llms_full_txt(secs))

    total = sum(len(pages) for _, pages in secs)
    print(f"wrote docs/llms.txt and docs/llms-full.txt ({total} pages across {len(secs)} nav sections)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
