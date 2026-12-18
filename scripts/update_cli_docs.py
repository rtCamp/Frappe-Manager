#!/usr/bin/env python3
import inspect
import json
import posixpath
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, get_args, get_origin

import typer
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from rich.console import Console

project_root = Path(__file__).parent.parent
TEMPLATES_DIR = Path(__file__).parent / "templates"
sys.path.insert(0, str(project_root))

console = Console()

# The name every generated command page and the README table tell the reader to type. Both
# `fm` and `fmx` install and run (pyproject's [project.scripts] registers both), but this is
# what we TELL people to type, so it is the name baked into generated titles, usage lines and
# examples.
PROG = "fmx"

# Related-guide links appended to generated command pages. Keyed by the output file stem the
# generator itself produces for a ROOT command or group (the only pages it writes: see the loop
# in generate_all_docs); URLs are relative to docs/lookup/commands/. A key naming anything else,
# such as a subcommand page the generator never emits, can never fire, and `_check_related_guides`
# below makes that an error instead of a silent no-op.
RELATED_GUIDES: dict[str, list[tuple[str, str]]] = {
    "switch": [("Deployment", "../configuration/deploy.md"), ("Rollback", "../../tasks/roll-back-a-release.md")],
    "bake": [("Deployment", "../configuration/deploy.md")],
    "prune": [("Deployment", "../configuration/deploy.md")],
    "ssl": [("Issuing a certificate", "../../tasks/issue-https-certificate.md")],
    "ngrok": [("Domains and remote access", "../../tasks/point-a-domain-at-a-bench.md")],
    "create": [("Runtimes: mount vs image", "../../understand/runtimes.md")],
    "restart": [("Inside the bench container", "../bench-container.md")],
    "update": [
        ("App management", "../../tasks/installing-an-app.md"),
        ("Python and Node versions", "../../tasks/changing-python-or-node-version.md"),
    ],
    "migrate": [("Migrations", "../migrations.md")],
    "logs": [("Logs and debugging", "../logs.md")],
}


def _check_related_guides(structure: dict) -> None:
    """Every RELATED_GUIDES key must name a root command or group the generator actually
    produces a page for. `ssl-dns-config-cloudflare` sat here after that page was removed (the
    generator only ever emits root-level pages, so a subcommand key like that one never fired),
    pointing at a file nothing else referenced either. Caught here instead of staying dead.
    """
    valid = {c["name"] for c in structure["commands"]} | {g["name"] for g in structure["groups"]}
    stale = sorted(set(RELATED_GUIDES) - valid)
    if stale:
        raise ValueError(f"RELATED_GUIDES names commands/groups the generator does not produce: {stale}")


# The published, versioned command pages -- not the GitHub wiki, which is unversioned and has
# drifted from the CLI these links are generated from. Same base as website/next.config.mjs's
# siteUrl + basePath.
DOCS_COMMAND_URL = "https://opensource.rtcamp.com/Frappe-Manager/lookup/commands/"

def append_related_section(md: str, name: str) -> str:
    links = RELATED_GUIDES.get(name)
    if not links:
        return md
    lines = "".join(f"- [{label}]({url})\n" for label, url in links)
    return md.rstrip("\n") + f"\n\n## See also\n\n{lines}"


def load_examples(app: typer.Typer) -> dict:
    try:
        from typer_examples import get_all_examples

        flat_examples_by_path = get_all_examples(app)
        nested_examples = {}

        for path_tuple, example_objects in flat_examples_by_path.items():
            current_level = nested_examples
            for segment in path_tuple[:-1]:
                if segment not in current_level:
                    current_level[segment] = {}
                current_level = current_level[segment]

            final_command = path_tuple[-1]
            current_level[final_command] = {
                "examples": [
                    {"desc": ex.desc, "code": ex.code, "detail": ex.detail, **ex.vars} for ex in example_objects
                ]
            }

        return nested_examples
    except ImportError:
        return {}


def value_metavar(annotation: Any) -> str | None:
    """The placeholder `--help` shows after an option that takes a value; None for bare flags."""
    import enum
    import types
    from typing import Literal

    origin = get_origin(annotation)
    if origin in (list, set, tuple):
        args = get_args(annotation)
        return value_metavar(args[0]) if args else "TEXT"
    if origin is types.UnionType or str(origin) == "typing.Union":
        for arg in get_args(annotation):
            if arg is not type(None):
                return value_metavar(arg)
        return None
    if origin is Literal:
        return "[" + "|".join(str(a) for a in get_args(annotation)) + "]"
    if isinstance(annotation, type):
        if issubclass(annotation, bool):
            return None
        if issubclass(annotation, enum.Enum):
            return "[" + "|".join(str(m.value) for m in annotation) + "]"
        if issubclass(annotation, int):
            return "INTEGER"
        if issubclass(annotation, float):
            return "FLOAT"
        if annotation.__name__ in ("Path", "PosixPath", "WindowsPath"):
            return "PATH"
    return "TEXT"


def extract_param_info(param_name: str, param: inspect.Parameter) -> dict[str, Any]:
    annotation = param.annotation
    default_val = param.default

    info = {
        "name": param_name,
        "required": default_val == inspect.Parameter.empty,
        "default": None,
        "type": "str",
        "help": "",
        "is_option": False,
        "is_argument": False,
        "metavar": None,
        "value_metavar": None,
        "option_names": [],
    }

    typer_info = None
    actual_type = annotation

    if get_origin(annotation) is not None:
        args = get_args(annotation)
        if args:
            if len(args) >= 2:
                actual_type = args[0]
                typer_info = args[1]
            elif len(args) == 1:
                actual_type = args[0]

            if hasattr(actual_type, "__name__"):
                info["type"] = actual_type.__name__

    if typer_info is not None:
        if hasattr(typer_info, "__class__"):
            class_name = typer_info.__class__.__name__

            if "OptionInfo" in class_name or "Option" in class_name:
                info["is_option"] = True
                info["value_metavar"] = getattr(typer_info, "metavar", None) or value_metavar(actual_type)
                if hasattr(typer_info, "help"):
                    info["help"] = typer_info.help or ""

                option_names = []
                if hasattr(typer_info, "param_decls") and typer_info.param_decls:
                    option_names.extend(typer_info.param_decls)

                if (
                    hasattr(typer_info, "default")
                    and isinstance(typer_info.default, str)
                    and typer_info.default.startswith("--")
                ):
                    if typer_info.default not in option_names:
                        option_names.append(typer_info.default)

                if not option_names:
                    option_names = [f"--{param_name.replace('_', '-')}"]

                info["option_names"] = option_names

                # Annotated params carry their default on the signature (`x: Annotated[...] = False`),
                # never on the OptionInfo, whose own `default` is Ellipsis. Reading only the latter
                # dropped the default off every option on every generated page.
                raw_default = None
                if hasattr(typer_info, "default") and typer_info.default is not None:
                    candidate = typer_info.default
                    if not (isinstance(candidate, str) and candidate.startswith("--")):
                        if candidate is not ... and str(candidate) != "Ellipsis":
                            raw_default = candidate
                if raw_default is None and default_val is not inspect.Parameter.empty:
                    if default_val is not ... and str(default_val) != "Ellipsis" and default_val is not None:
                        raw_default = default_val
                if raw_default is not None and not isinstance(raw_default, typer.models.ParameterInfo):
                    if isinstance(raw_default, bool):
                        info["default"] = "true" if raw_default else "false"
                    elif hasattr(raw_default, "value"):
                        info["default"] = str(raw_default.value)
                    else:
                        info["default"] = str(raw_default)

            elif "ArgumentInfo" in class_name or "Argument" in class_name:
                info["is_argument"] = True
                if hasattr(typer_info, "help"):
                    info["help"] = typer_info.help or ""
                # The metavar, when the command sets one, is what the CLI's own usage line shows.
                # Falling back to the parameter name printed `BENCHNAME` for arguments that accept
                # `BENCH/SITE`, so the generated page contradicted `--help` on the one thing a
                # reader goes there to learn: the shape of the argument.
                if getattr(typer_info, "metavar", None):
                    info["metavar"] = typer_info.metavar

    if not info["is_option"] and not info["is_argument"]:
        # A parameter declared the old way (`check: bool = typer.Option(...)`) carries its
        # OptionInfo as the DEFAULT, not inside an Annotated, so the Annotated branch above
        # never sees it and the flag vanishes from the page while `--help` still shows it.
        # `fmx self update-images --check` shipped undocumented exactly this way. Refuse,
        # rather than generate a page that is quietly missing a flag.
        if isinstance(default_val, typer.models.ParameterInfo):
            raise SystemExit(
                f"{param_name}: declare typer parameters as Annotated[T, typer.Option(...)] = default. "
                f"The {type(default_val).__name__} form is invisible to this generator and the flag would "
                f"be missing from the generated page."
            )
        if default_val != inspect.Parameter.empty:
            if default_val is not ... and str(default_val) != "Ellipsis":
                info["default"] = str(default_val)

    return info


def extract_command_info(command_info: typer.models.CommandInfo) -> dict[str, Any]:
    callback = command_info.callback

    if callback is None:
        return {
            "name": command_info.name or "unknown",
            "description": "",
            "params": [],
        }

    doc = inspect.getdoc(callback) or ""
    sig = inspect.signature(callback)

    params = []
    for param_name, param in sig.parameters.items():
        if param_name in ("ctx", "self"):
            continue

        param_info = extract_param_info(param_name, param)
        params.append(param_info)

    return {
        "name": command_info.name or callback.__name__,
        "description": doc,
        "params": params,
        "callback": callback,
    }


def extract_typer_structure(app: typer.Typer, path: list[str] | None = None) -> dict:
    if path is None:
        path = []

    # Explicit typing helps static analyzers understand the shape
    structure: dict[str, Any] = {
        "path": path,
        "commands": [],
        "groups": [],
    }

    for cmd in app.registered_commands:
        cmd_info = extract_command_info(cmd)
        cmd_info["path"] = path + [cmd_info["name"]]
        structure["commands"].append(cmd_info)

    for group in app.registered_groups:
        group_name = group.name
        if not group_name:
            continue

        group_typer = group.typer_instance
        if group_typer is None:
            continue

        group_path = path + [group_name]

        sub_structure = extract_typer_structure(group_typer, group_path)
        group_help = group.help or ""
        if not group_help and group_typer.info.help:
            group_help = group_typer.info.help
        if not group_help and group_typer.registered_callback is not None:
            group_help = inspect.getdoc(group_typer.registered_callback.callback) or ""

        structure["groups"].append(
            {
                "name": group_name,
                "path": group_path,
                "help": group_help.strip(),
                "structure": sub_structure,
            }
        )

    return structure


def get_examples_for_command(examples_data: dict, command_path: list[str]) -> list[dict] | None:
    current = examples_data

    for segment in command_path:
        if segment not in current:
            return None
        current = current[segment]

    if "examples" in current:
        return current["examples"]

    return None


def format_examples(examples: list[dict], command_path: list[str], level: int, benchname: str | None = None) -> str:
    if not examples:
        return ""

    from frappe_manager import STABLE_APP_BRANCH_MAPPING_LIST
    from frappe_manager.utils.example_vars import DEFAULT_BENCHNAME, DEFAULT_SITENAME

    md = "\n" + "#" * level + " Examples\n\n"

    for example in examples:
        desc = example.get("desc", "")
        code = example.get("code", "")
        detail = example.get("detail", "")
        # A generated page has no command line to read an address from, so it renders the same
        # placeholders a bare `fmx <cmd> --help` does. `frappe_manager.utils.example_vars` owns
        # both, and resolves them from the typed address when there is one.
        custom_benchname = example.get("benchname", benchname or DEFAULT_BENCHNAME)

        template_vars = {
            "benchname": custom_benchname,
            "sitename": DEFAULT_SITENAME,
            "domain": "example.com",
            "default_version": STABLE_APP_BRANCH_MAPPING_LIST["frappe"],
        }

        desc_formatted = desc.format(**template_vars)
        md += "#" * (level + 1) + f" {desc_formatted}\n\n"

        if detail:
            detail_formatted = detail.format(**template_vars)
            md += f"{detail_formatted}\n\n"

        cmd = f"{PROG} {' '.join(command_path)}"
        if code and code.strip():
            code_formatted = code.format(**template_vars)
            cmd += f" {code_formatted}"

        md += f"```bash\n{cmd}\n```\n\n"

    return md


def generate_command_markdown(cmd_info: dict, examples_data: dict, level: int = 1) -> str:
    heading = "#" * level
    command_path = cmd_info["path"]
    full_command = PROG + " " + " ".join(command_path)

    md = f"{heading} `{full_command}`\n\n"

    description = cmd_info["description"].strip() if cmd_info["description"] else ""
    if description:
        md += f"{description}\n\n"

    md += "**Usage**:\n\n```console\n"
    md += f"$ {full_command}"

    arguments = [p for p in cmd_info["params"] if p["is_argument"]]
    for arg in arguments:
        md += f" {arg.get('metavar') or arg['name'].upper()}"

    if any(p["is_option"] for p in cmd_info["params"]):
        md += " [OPTIONS]"

    md += "\n```\n\n"

    if arguments:
        md += "**Arguments**:\n\n"
        for arg in arguments:
            arg_text = f"* `{arg.get('metavar') or arg['name'].upper()}`"
            if arg["help"]:
                arg_text += f": {arg['help']}"
            if arg["required"]:
                arg_text += "  [required]"
            md += f"{arg_text}\n"
        md += "\n"

    options = [p for p in cmd_info["params"] if p["is_option"]]
    if options:
        md += "**Options**:\n\n"
        for opt in options:
            opt_names = opt.get("option_names", [f"--{opt['name'].replace('_', '-')}"])
            signature = ", ".join(opt_names)
            metavar = opt.get("value_metavar")
            if metavar:
                signature += f" {metavar}"
            opt_text = f"* `{signature}`"
            if opt["help"]:
                opt_text += f": {opt['help']}"
            default = opt["default"]
            if default and default not in ("None", "[]", "()", "{}"):
                opt_text += f"  [default: {default}]"
            md += f"{opt_text}\n"
        md += "\n"

    examples = None
    callback = cmd_info.get("callback")
    if callback is not None:
        examples_list = getattr(callback, "_typer_examples", None)
        if examples_list:
            examples = [
                {"desc": ex.desc, "code": ex.code, "detail": getattr(ex, "detail", ""), **getattr(ex, "vars", {})}
                for ex in examples_list
            ]

    if not examples:
        examples = get_examples_for_command(examples_data, command_path)

    if examples:
        md += format_examples(examples, command_path, level=level + 1)

    return md


def _subcommand_rows(structure: dict, prefix: str) -> list[tuple[str, str]]:
    rows = []
    for cmd in structure["commands"]:
        desc = cmd["description"].split("\n")[0] if cmd["description"] else ""
        rows.append((f"{prefix} {cmd['name']}", desc))
    for sub in structure["groups"]:
        desc = sub.get("help", "").split("\n")[0]
        rows.append((f"{prefix} {sub['name']}", desc))
    return rows


def _anchor(command: str) -> str:
    return "#" + command.replace(" ", "-")


def generate_group_markdown(group_info: dict, examples_data: dict, level: int = 1) -> str:
    heading = "#" * level
    group_path = group_info["path"]
    full_command = PROG + " " + " ".join(group_path)

    md = f"{heading} `{full_command}`\n\n"

    group_help = group_info.get("help", "").strip()
    if group_help:
        md += f"{group_help}\n\n"

    md += "**Usage**:\n\n```console\n"
    md += f"$ {full_command} COMMAND [ARGS]...\n```\n\n"

    structure = group_info["structure"]
    rows = _subcommand_rows(structure, full_command)
    if rows:
        md += "| Command | Description |\n|---|---|\n"
        for command, desc in rows:
            md += f"| [`{command}`]({_anchor(command)}) | {desc} |\n"
        md += "\n"

    for cmd in structure["commands"]:
        md += "\n" + generate_command_markdown(cmd, examples_data, level=level + 1)

    for sub_group in structure["groups"]:
        md += "\n" + generate_group_markdown(sub_group, examples_data, level=level + 1)

    return md


# MDX output: the post-bake format, emitted straight from the live CLI's structured
# data with no intermediate bullet list and no scripts/docs_to_mdx.py conversion pass.
# Duplicated in full rather than imported, because docs_to_mdx.py is deleted at the
# bake and this script has to go on generating pages without it.


def _mkdocs_slugify(text: str) -> str:
    # Matches docs_to_mdx.py's mkdocs_slugify exactly: an Example heading's anchor
    # must come out the same whether this page was generated via the converter
    # or straight to MDX, or an existing deep link into a converted page breaks.
    value = unicodedata.normalize("NFKD", text)
    value = value.encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^\w\s-]", "", value).strip().lower()
    return re.sub(r"[-\s]+", "-", value)


def _plaintext(s: str) -> str:
    s = re.sub(r"`([^`]*)`", r"\1", s)
    return re.sub(r"\*\*([^*]*)\*\*", r"\1", s).strip()


def _unique_heading_id(candidate: str, seen: set[str]) -> str:
    id_ = candidate or "section"
    while id_ in seen:
        m = re.match(r"^(.*)_([0-9]+)$", id_)
        id_ = f"{m.group(1)}_{int(m.group(2)) + 1}" if m else f"{id_}_1"
    seen.add(id_)
    return id_


_AUTOLINK_RE = re.compile(r"<(https?://[^<>\s]+)>")


def escape_mdx_text(text: str) -> str:
    """Same escaping docs_to_mdx.py's escape_leaf_text does: MDX treats every bare
    '<' as a JSX tag open, not just ones shaped like a placeholder, and help text
    routinely has one ('<repo>-nginx:<tag>', '<bench>'). Protect inline-code spans
    first so a backticked example keeps its own '<' untouched."""
    spans: list[str] = []

    def stash(m: re.Match) -> str:
        spans.append(m.group(0))
        return f"\x00{len(spans) - 1}\x00"

    protected = re.sub(r"`[^`\n]*`", stash, text)
    protected = _AUTOLINK_RE.sub(lambda m: f"[{m.group(1)}]({m.group(1)})", protected)
    protected = re.sub(r"<", "&lt;", protected)
    return re.sub(r"\x00(\d+)\x00", lambda m: spans[int(m.group(1))], protected)


def jsx_attr(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', "&quot;") + '"'


def yaml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


_DESCRIPTION_EMOJI_RE = re.compile(r"^[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")


def _trim_at_colon(raw_candidate: str) -> str:
    s = raw_candidate.strip()
    if not s.endswith(":"):
        return s
    trimmed = s[:-1].strip()
    return trimmed if len(_plaintext(trimmed).split()) >= 5 else s


def _is_good_description(raw_candidate: str) -> bool:
    s = _plaintext(_trim_at_colon(raw_candidate)).strip()
    if not s or _DESCRIPTION_EMOJI_RE.match(s):
        return False
    return len(s.split()) >= 3


def extract_frontmatter_description(description: str) -> str:
    """Mirrors docs_to_mdx.py's extract_description (first good sentence of the
    first paragraph), so a page generated straight to MDX carries the same OG/
    search/llms.txt description a converter run on the .md form would have."""
    first_paragraph = description.strip().split("\n\n", 1)[0]
    raw_text = " ".join(ln.strip() for ln in first_paragraph.splitlines())
    sentences = [m.group(1) for m in re.finditer(r"(.{1,400}?[.!?])(?:\s|$)", raw_text)] or [raw_text]
    for candidate in sentences:
        if _is_good_description(candidate):
            return _plaintext(_trim_at_colon(candidate)).strip()
    raise SystemExit(f"no usable frontmatter description in: {description!r}")


def resolve_see_also_href(target: str) -> str:
    """A RELATED_GUIDES target is a .md path relative to docs/lookup/commands/, written
    the way the pre-bake .md page links it; Fumadocs serves every page as its own
    pseudo-directory (trailingSlash routing), so the href one level up is
    '/deploy', not the naive relative 'deploy.md' or '../deploy'."""
    base, _, anchor = target.partition("#")
    stem = base[:-3] if base.endswith(".md") else base
    resolved = posixpath.normpath(posixpath.join("lookup/commands", stem))
    if resolved == "index":
        resolved = ""
    elif resolved.endswith("/index"):
        resolved = resolved[: -len("/index")]
    href = f"/{resolved}" if resolved else "/"
    return href + (f"#{anchor}" if anchor else "")


def _build_examples_mdx_data(
    examples: list[dict], command_path: list[str], level: int, heading_ids: set[str], benchname: str | None = None
) -> dict | None:
    """Plain data for templates/_macros.j2's command_body macro. Example variable
    substitution (desc/code/detail .format(**template_vars)) stays here: those are CLI
    data values, not markup, and belong next to STABLE_APP_BRANCH_MAPPING_LIST."""
    if not examples:
        return None

    from frappe_manager import STABLE_APP_BRANCH_MAPPING_LIST
    from frappe_manager.utils.example_vars import DEFAULT_BENCHNAME, DEFAULT_SITENAME

    anchor = _unique_heading_id("examples", heading_ids)
    items = []
    for example in examples:
        desc = example.get("desc", "")
        code = example.get("code", "")
        detail = example.get("detail", "")
        # No command line to read an address from on a generated page, so these are the same
        # placeholders a bare `fmx <cmd> --help` prints; `frappe_manager.utils.example_vars`
        # owns both and fills them from the typed address when there is one.
        template_vars = {
            "benchname": example.get("benchname", benchname or DEFAULT_BENCHNAME),
            "sitename": DEFAULT_SITENAME,
            "domain": "example.com",
            "default_version": STABLE_APP_BRANCH_MAPPING_LIST["frappe"],
        }

        desc_formatted = desc.format(**template_vars)
        item_anchor = _unique_heading_id(_mkdocs_slugify(_plaintext(desc_formatted)), heading_ids)

        cmd = f"{PROG} {' '.join(command_path)}"
        if code and code.strip():
            cmd += f" {code.format(**template_vars)}"

        items.append(
            {
                "anchor": item_anchor,
                "heading": escape_mdx_text(desc_formatted),
                "detail": escape_mdx_text(detail.format(**template_vars)) if detail else None,
                "cmd": cmd,
            }
        )
    return {"level": level, "anchor": anchor, "entries": items}


def build_command_mdx_data(
    cmd_info: dict, examples_data: dict, level: int, heading_ids: set[str], emit_heading: bool = True
) -> dict:
    """Plain data for command.mdx.j2 / group.mdx.j2's shared command_body macro: anchor
    uniqueness (_unique_heading_id) and MDX escaping happen here so the template only
    arranges markup, never computes an id or escapes text."""
    command_path = cmd_info["path"]
    full_command = PROG + " " + " ".join(command_path)

    heading = None
    if emit_heading:
        anchor = _unique_heading_id(full_command.replace(" ", "-"), heading_ids)
        heading = {"level": level, "text": full_command, "anchor": anchor}

    sec_level = level + 1
    arguments = [p for p in cmd_info["params"] if p["is_argument"]]
    usage = full_command
    for arg in arguments:
        usage += f" {arg.get('metavar') or arg['name'].upper()}"
    if any(p["is_option"] for p in cmd_info["params"]):
        usage += " [OPTIONS]"
    usage_section = {"level": sec_level, "anchor": _unique_heading_id("usage", heading_ids), "line": usage}

    description = cmd_info["description"].strip() if cmd_info["description"] else ""
    description = escape_mdx_text(description) if description else None

    examples = None
    callback = cmd_info.get("callback")
    if callback is not None:
        examples_list = getattr(callback, "_typer_examples", None)
        if examples_list:
            examples = [
                {"desc": ex.desc, "code": ex.code, "detail": getattr(ex, "detail", ""), **getattr(ex, "vars", {})}
                for ex in examples_list
            ]
    if not examples:
        examples = get_examples_for_command(examples_data, command_path)
    examples_section = _build_examples_mdx_data(examples, command_path, sec_level, heading_ids) if examples else None

    arguments_section = None
    if arguments:
        items = []
        for arg in arguments:
            attrs = f"name={jsx_attr(arg.get('metavar') or arg['name'].upper())}"
            if arg["required"]:
                attrs += " required"
            items.append({"attrs": attrs, "help": escape_mdx_text(arg["help"]) if arg["help"] else None})
        arguments_section = {
            "level": sec_level,
            "anchor": _unique_heading_id("arguments", heading_ids),
            "entries": items,
        }

    options = [p for p in cmd_info["params"] if p["is_option"]]
    options_section = None
    if options:
        items = []
        for opt in options:
            opt_names = opt.get("option_names", [f"--{opt['name'].replace('_', '-')}"])
            attrs = f"flag={jsx_attr(', '.join(opt_names))}"
            if opt.get("value_metavar"):
                attrs += f" placeholder={jsx_attr(opt['value_metavar'])}"
            default = opt["default"]
            if default and default not in ("None", "[]", "()", "{}"):
                attrs += f" default={jsx_attr(default)}"
            items.append({"attrs": attrs, "help": escape_mdx_text(opt["help"]) if opt["help"] else None})
        options_section = {"level": sec_level, "anchor": _unique_heading_id("options", heading_ids), "entries": items}

    return {
        "heading": heading,
        "usage": usage_section,
        "description": description,
        "examples": examples_section,
        "arguments": arguments_section,
        "options": options_section,
    }


def build_group_mdx_data(
    group_info: dict, examples_data: dict, level: int, heading_ids: set[str], emit_heading: bool = True
) -> dict:
    """Plain data for group.mdx.j2. A group's own shape (title, help, usage, subcommand
    table) is unaffected by the per-command reorder; each child carries its own shape."""
    group_path = group_info["path"]
    full_command = PROG + " " + " ".join(group_path)

    heading = None
    if emit_heading:
        anchor = _unique_heading_id(full_command.replace(" ", "-"), heading_ids)
        heading = {"level": level, "text": full_command, "anchor": anchor}

    group_help = group_info.get("help", "").strip()
    group_help = escape_mdx_text(group_help) if group_help else None

    sec_level = level + 1
    usage_section = {
        "level": sec_level,
        "anchor": _unique_heading_id("usage", heading_ids),
        "line": f"{full_command} COMMAND [ARGS]...",
    }

    structure = group_info["structure"]
    rows = _subcommand_rows(structure, full_command)
    table = None
    if rows:
        table = [
            {"command": command, "anchor": _anchor(command), "description": escape_mdx_text(desc)}
            for command, desc in rows
        ]

    children = [
        {"kind": "command", "data": build_command_mdx_data(cmd, examples_data, sec_level, heading_ids)}
        for cmd in structure["commands"]
    ]
    children.extend(
        {"kind": "group", "data": build_group_mdx_data(sub_group, examples_data, sec_level, heading_ids)}
        for sub_group in structure["groups"]
    )

    return {"heading": heading, "help": group_help, "usage": usage_section, "table": table, "children": children}


# HTML autoescape would double-escape the MDX this renders (escape_mdx_text/jsx_attr already
# handle '<' and quotes for that output); these templates emit Markdown, not HTML.
_jinja_env = Environment(  # noqa: S701
    loader=FileSystemLoader(TEMPLATES_DIR),
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
    undefined=StrictUndefined,
)


def generate_command_mdx(
    cmd_info: dict, examples_data: dict, level: int, heading_ids: set[str], emit_heading: bool = True
) -> list[str]:
    data = build_command_mdx_data(cmd_info, examples_data, level, heading_ids, emit_heading)
    return _jinja_env.get_template("command.mdx.j2").render(command=data).split("\n")


def generate_group_mdx(
    group_info: dict, examples_data: dict, level: int, heading_ids: set[str], emit_heading: bool = True
) -> list[str]:
    data = build_group_mdx_data(group_info, examples_data, level, heading_ids, emit_heading)
    return _jinja_env.get_template("group.mdx.j2").render(group=data).split("\n")


def append_related_section_mdx(lines: list[str], name: str, heading_ids: set[str]) -> list[str]:
    links = RELATED_GUIDES.get(name)
    if not links:
        return lines
    anchor = _unique_heading_id("see-also", heading_ids)
    out = [*lines, "", f"## See also [#{anchor}]", ""]
    out.extend(f"- [{label}]({resolve_see_also_href(url)})" for label, url in links)
    return out


def update_wiki_home(home_path: Path, structure: dict) -> bool:
    if not home_path.exists():
        console.print(f"[yellow]Warning: Home.md not found at {home_path}[/yellow]")
        return False

    content = home_path.read_text()

    commands_start = content.find("#### **Commands**:")
    if commands_start == -1:
        console.print("[yellow]Warning: Commands section not found in Home.md[/yellow]")
        return False

    commands_lines = ["#### **Commands**:\n\n"]

    all_items = []

    for cmd in sorted(structure["commands"], key=lambda x: x["name"]):
        desc = cmd["description"].split("\n")[0] if cmd["description"] else f"{cmd['name'].title()} command"
        all_items.append((cmd["name"], desc))

    for group in sorted(structure["groups"], key=lambda x: x["name"]):
        desc = f"{group['name'].title()} commands."
        all_items.append((group["name"], desc))

    for cmd_name, desc in all_items:
        commands_lines.append(f"* [`{cmd_name}`]({DOCS_COMMAND_URL}{cmd_name}/): {desc}\n")

    commands_lines.append("\n")
    new_commands = "".join(commands_lines)

    section_end = content.find("\n\n### `fmx`", commands_start)
    if section_end == -1:
        section_end = content.find("\n###", commands_start + 10)
    if section_end == -1:
        section_end = len(content)

    new_content = content[:commands_start] + new_commands + content[section_end:]

    home_path.write_text(new_content)
    return True


def update_wiki_sidebar(sidebar_path: Path, structure: dict) -> bool:
    if not sidebar_path.exists():
        console.print(f"[yellow]Warning: _Sidebar.md not found at {sidebar_path}[/yellow]")
        return False

    content = sidebar_path.read_text()

    commands_start = content.find("### [:arrow_forward: Commands]")
    if commands_start == -1:
        console.print("[yellow]Warning: Commands section not found in _Sidebar.md[/yellow]")
        return False

    commands_lines = [" ### [:arrow_forward: Commands](https://github.com/rtCamp/frappe-manager/wiki#commands)\n"]

    all_items = []

    for cmd in sorted(structure["commands"], key=lambda x: x["name"]):
        all_items.append(cmd["name"])

    for group in sorted(structure["groups"], key=lambda x: x["name"]):
        all_items.append(group["name"])

    for cmd_name in all_items:
        commands_lines.append(f"> - [{cmd_name}]({DOCS_COMMAND_URL}{cmd_name}/)\n")

    commands_lines.append("\n")
    new_commands = "".join(commands_lines)

    section_end = content.find("\n ### [:question: FAQ Topics", commands_start)
    if section_end == -1:
        section_end = content.find("\n ###", commands_start + 10)
    if section_end == -1:
        section_end = len(content)

    new_content = content[:commands_start] + new_commands + content[section_end:]

    sidebar_path.write_text(new_content)
    return True


def update_readme_command_reference(readme_path: Path, structure: dict) -> bool:
    if not readme_path.exists():
        console.print(f"[yellow]Warning: README.md not found at {readme_path}[/yellow]")
        return False

    content = readme_path.read_text()

    table_start = content.find("## 📋 Command Reference")
    if table_start == -1:
        console.print("[yellow]Warning: Command Reference section not found in README.md[/yellow]")
        return False

    table_lines = [
        "## 📋 Command Reference\n",
        "\n",
        "| Command | Description | Documentation |\n",
        "|---------|-------------|---------------|\n",
    ]

    all_items = []

    for cmd in sorted(structure["commands"], key=lambda x: x["name"]):
        desc = cmd["description"].split("\n")[0] if cmd["description"] else f"{cmd['name'].title()} command"
        desc = desc[0].upper() + desc[1:] if desc else desc
        all_items.append((cmd["name"], desc, f"{DOCS_COMMAND_URL}{cmd['name']}/"))

    for group in sorted(structure["groups"], key=lambda x: x["name"]):
        desc = f"Manage {group['name']}"
        desc = desc[0].upper() + desc[1:] if desc else desc
        all_items.append(
            (group["name"], desc, f"{DOCS_COMMAND_URL}{group['name']}/")
        )

    all_items.sort(key=lambda x: x[0])

    for cmd_name, desc, link in all_items:
        table_lines.append(f"| `{PROG} {cmd_name}` | {desc} | [Wiki: {cmd_name.title()}]({link}) |\n")

    table_lines.append("\n")
    table_lines.append(
        f"> 💡 **Tip**: Use `{PROG} <command> --help` to see detailed options and examples for any command.\n"
    )

    new_table = "".join(table_lines)

    section_end = content.find("\n## ", table_start + 10)
    if section_end == -1:
        section_end = len(content)

    new_content = content[:table_start] + new_table + content[section_end:]

    readme_path.write_text(new_content)
    return True


def normalize_markdown(md: str) -> str:
    """Collapse the blank-line runs the section builders leave behind, so a regenerate is a no-op."""
    import re

    return re.sub(r"\n{3,}", "\n\n", md).rstrip("\n") + "\n"


AGENT_SKILL_SOURCE = project_root / "frappe_manager" / "agent_skill" / "SKILL.md"
AGENT_SKILL_DOC = project_root / "docs" / "lookup" / "agent-skill.mdx"

_SKILL_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.S)


def parse_skill_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split SKILL.md's own YAML header from its body. `name` and `description` are both
    single scalar lines, the only two fields a skill harness reads, so a full YAML parser is
    not worth the dependency for them.
    """
    m = _SKILL_FRONTMATTER_RE.match(text)
    if not m:
        raise SystemExit(f"{AGENT_SKILL_SOURCE}: no YAML frontmatter block")
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        key, _, value = line.partition(":")
        value = value.strip()
        # A value with ": " must be quoted in SKILL.md for real YAML parsers; unquote it here.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        meta[key.strip()] = value
    return meta, m.group(2)


# One physical line per paragraph, matching every other authored .mdx page in this tree.
_AGENT_SKILL_PREAMBLE = (
    "This is the file `fmx self skill` prints: a ready-made skill file that teaches an AI coding agent fmx's address grammar, JSON envelope and traps, so it stops guessing flags and subcommands. Get the real file from the command, not by copying this page, and save it where your harness looks for skills:\n"
    "\n"
    "```bash\n"
    "fmx self skill > .claude/skills/fmx/SKILL.md\n"
    "```\n"
    "\n"
    "The real file opens with a YAML header (`name`, `description`) a skill harness reads to decide when to load it. This page strips that header to render as a normal doc below, so pasting the body alone will not produce a file any harness recognizes: always get it from `fmx self skill`.\n"
    "\n"
    "For driving fmx yourself from a script instead of handing it to an agent, see [Driving fmx from a script or an agent](/lookup/scripting).\n"
)


def generate_agent_skill_doc() -> Path:
    """The docs page for the agent skill is the skill's own body, never hand-copied: two
    copies of a ~140-line contract would drift within a release. The skill's own frontmatter
    is harness metadata (what `fmx self skill` prints verbatim), not page metadata, so it is
    re-expressed as MDX frontmatter rather than rendered as a literal YAML block -- Fumadocs
    would otherwise show it as a fenced code block, not parse it as config. The body's own H1
    is dropped the same way a generated command page never repeats its frontmatter title.
    """
    raw = AGENT_SKILL_SOURCE.read_text()
    meta, body = parse_skill_frontmatter(raw)
    body = body.lstrip("\n")
    h1 = re.match(r"# (.+)\n", body)
    if not h1:
        raise SystemExit(f"{AGENT_SKILL_SOURCE}: body does not open with an H1")
    title = h1.group(1).strip()
    body = body[h1.end() :].lstrip("\n")

    frontmatter = f"---\ntitle: {yaml_str(title)}\ndescription: {yaml_str(meta['description'])}\n---\n"
    marker = (
        "{/* Generated by scripts/update_cli_docs.py from frappe_manager/agent_skill/SKILL.md. "
        "Do not edit by hand. */}\n"
    )
    content = normalize_markdown(frontmatter + "\n" + marker + "\n" + _AGENT_SKILL_PREAMBLE + "\n" + body)
    AGENT_SKILL_DOC.parent.mkdir(parents=True, exist_ok=True)
    AGENT_SKILL_DOC.write_text(content)
    return AGENT_SKILL_DOC


def generate_all_docs(output_dir: Path, update_readme: bool = False, fmt: str = "mdx") -> dict:
    console.print("[bold blue]Generating CLI documentation...[/bold blue]")

    from frappe_manager.commands import app

    examples_data = load_examples(app)
    console.print("[green]✓[/green] Loaded examples from command decorators (if any)")

    structure = extract_typer_structure(app)
    _check_related_guides(structure)
    console.print(
        f"[green]✓[/green] Extracted {len(structure['commands'])} commands and {len(structure['groups'])} groups"
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    # If the provided output_dir already points to a `commands` folder, use it directly.
    if output_dir.name == "commands":
        commands_dir = output_dir
    else:
        commands_dir = output_dir / "commands"
    commands_dir.mkdir(exist_ok=True)

    generated_files = []

    for cmd_info in structure["commands"]:
        cmd_name = cmd_info["name"]
        if fmt == "mdx":
            heading_ids: set[str] = set()
            body = generate_command_mdx(cmd_info, examples_data, level=1, heading_ids=heading_ids, emit_heading=False)
            body = append_related_section_mdx(body, cmd_name, heading_ids)
            title = PROG + " " + " ".join(cmd_info["path"])
            description = extract_frontmatter_description(cmd_info["description"] or "")
            frontmatter = f"---\ntitle: {yaml_str(title)}\ndescription: {yaml_str(description)}\n---\n"
            content = normalize_markdown(frontmatter + "\n" + "\n".join(body) + "\n")
            output_file = commands_dir / f"{cmd_name}.mdx"
        else:
            content = normalize_markdown(append_related_section(generate_command_markdown(cmd_info, examples_data, level=1), cmd_name))
            output_file = commands_dir / f"{cmd_name}.md"
        output_file.write_text(content)
        generated_files.append(output_file)
        console.print(f"[green]✓[/green] Generated {output_file.relative_to(output_dir)}")

    for group_info in structure["groups"]:
        group_name = group_info["name"]
        if fmt == "mdx":
            heading_ids = set()
            body = generate_group_mdx(group_info, examples_data, level=1, heading_ids=heading_ids, emit_heading=False)
            body = append_related_section_mdx(body, group_name, heading_ids)
            title = PROG + " " + " ".join(group_info["path"])
            description = extract_frontmatter_description(group_info.get("help", "") or "")
            frontmatter = f"---\ntitle: {yaml_str(title)}\ndescription: {yaml_str(description)}\n---\n"
            content = normalize_markdown(frontmatter + "\n" + "\n".join(body) + "\n")
            output_file = commands_dir / f"{group_name}.mdx"
        else:
            content = normalize_markdown(append_related_section(generate_group_markdown(group_info, examples_data, level=1), group_name))
            output_file = commands_dir / f"{group_name}.md"
        output_file.write_text(content)
        generated_files.append(output_file)
        console.print(f"[green]✓[/green] Generated {output_file.relative_to(output_dir)}")

    home_path = output_dir / "Home.md"
    if home_path.exists():
        if update_wiki_home(home_path, structure):
            console.print(f"[green]✓[/green] Updated Home.md commands section")
        else:
            console.print(f"[yellow]![/yellow] Could not update Home.md")

    sidebar_path = output_dir / "_Sidebar.md"
    if sidebar_path.exists():
        if update_wiki_sidebar(sidebar_path, structure):
            console.print(f"[green]✓[/green] Updated _Sidebar.md commands section")
        else:
            console.print(f"[yellow]![/yellow] Could not update _Sidebar.md")

    if update_readme:
        readme_path = project_root / "README.md"
        if update_readme_command_reference(readme_path, structure):
            console.print(f"[green]✓[/green] Updated README.md command reference")
        else:
            console.print(f"[yellow]![/yellow] Could not update README.md")

    if fmt == "mdx":
        generate_agent_skill_doc()
        generated_files.append(AGENT_SKILL_DOC)
        console.print(f"[green]✓[/green] Generated {AGENT_SKILL_DOC.relative_to(project_root)}")
    console.print(f"\n[bold green]✓ Generated {len(generated_files)} documentation files[/bold green]")
    console.print(f"Output directory: {output_dir}")

    return {"structure": structure, "examples_data": examples_data, "generated_files": generated_files}


def main():
    import argparse
    import os

    parser = argparse.ArgumentParser(description="Generate CLI documentation for Frappe Manager")
    parser.add_argument(
        "--update-readme",
        action="store_true",
        help="Update command reference table in README.md",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        help="Output directory for generated docs (overrides WIKI_DIR env var)",
    )
    parser.add_argument(
        "--format",
        choices=["md", "mdx"],
        default="mdx",
        help=(
            "'mdx' (default): Fumadocs components directly, which is what docs/ holds. "
            "'md' writes the retired mkdocs-material dialect, kept only for comparing output."
        ),
    )
    args = parser.parse_args()

    if args.output_dir:
        output_dir = Path(args.output_dir)
        console.print(f"[blue]Using --output-dir argument: {output_dir}[/blue]")
    else:
        # Prefer DOCS_COMMANDS_DIR for new behaviour, fall back to WIKI_DIR for backward compatibility
        docs_commands_env = os.getenv("DOCS_COMMANDS_DIR")
        if docs_commands_env:
            output_dir = Path(docs_commands_env)
            console.print(f"[blue]Using DOCS_COMMANDS_DIR environment variable: {output_dir}[/blue]")
        else:
            wiki_dir_env = os.getenv("WIKI_DIR")
            if wiki_dir_env:
                output_dir = Path(wiki_dir_env)
                console.print(f"[blue]Using WIKI_DIR environment variable: {output_dir}[/blue]")
            else:
                # Default to repository docs/lookup/commands path
                output_dir = project_root / "docs" / "lookup" / "commands"
                console.print(f"[yellow]No WIKI_DIR/DOCS_COMMANDS_DIR found, using: {output_dir}[/yellow]")

    try:
        generate_all_docs(output_dir, update_readme=args.update_readme, fmt=args.format)
    except Exception as e:
        console.print(f"[bold red]Error: {e}[/bold red]")
        import traceback

        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
