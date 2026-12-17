"""What fmx can do, as data: the answer to `--help --json`.

One walk of the live Typer app, so the catalogue is wrong only when fmx is. The whole thing is
~97 KB compact, a quarter of a small context window, which is why a caller asks for the index
first and one command second rather than taking a single dump.
"""

from enum import Enum
from typing import Any, Literal, get_args, get_origin

# Annotated as Any, not click: typer vendors its own click, and the objects walked here are
# typer's classes, which are not instances of the installed click's.
Command = Any
Parameter = Any


def _summary(command: Command) -> str:
    """The first SENTENCE, not the first line: typer paragraphs are one source line each, so a
    command that states a precondition in its opening paragraph put 374 characters into an index
    whose whole point is being cheap to read."""
    first = (command.help or "").strip().partition("\n")[0]
    head, stop, _ = first.partition(". ")
    return f"{head}." if stop else first


# The commands that only REPORT, named one by one. Derived from the last word, `shell`, `compose`
# and `code` read as readers and run whatever you hand the container, and `services ports`
# republishes the proxy. An agent is told a reader is safe to call speculatively, so a wrong
# entry here is the most expensive field in the catalogue.
READERS = frozenset(
    {
        "info",
        "list",
        "logs",
        "apps list",
        "domain list",
        "ssl list",
        "ssl ca status",
        "services info",
        "services trusted-proxies status",
        "auth status",
        "tools status",
        "maintenance status",
        "telemetry status",
    }
)

# Rules an agent cannot learn from any single command's schema, because they live ABOVE the
# command: the address grammar, the shared nouns, and the conventions a flag or exit code only
# means something once you already know it from elsewhere. Read once per session, not once per
# command, so this stays under 1.5 KB rather than growing with the catalogue. Shapes and their
# command counts are measured by tests against the live app, so a renamed metavar or an
# abandoned flag fails `docslint.py` rather than going stale here.
CONCEPTS: dict[str, Any] = {
    # No command counts here: they are a fact about the CLI that changes every time a command is
    # added, and nothing checks them. The docs linter verifies the SHAPES against the live app.
    "addresses": {
        "BENCH": "one bench, by name",
        "BENCH(/SITE)": "bare bench = primary site; BENCH/SITE = one site",
        "BENCH(/DOMAIN)": "bare bench = primary site; BENCH/DOMAIN = one hostname",
        "BENCH(/SITE|all)": "BENCH/SITE = one site; BENCH/all = every site",
        "BENCH|all": "a bench, or 'all' for every bench fmx manages",
        "BENCH(/DOMAIN)|all": "one bench's domain, one bench, or every bench (fmx ssl renew)",
        "PROVIDER": "a DNS provider's credential set (fmx ssl dns-config)",
        "APP:REF...": "appname:ref or org/repo:ref[#subdir], repeatable",
        "DOMAIN...": "alias domains, repeatable",
        "DOMAIN": "a single hostname",
        "(BENCH/)SITE": "a site of the bench being acted on, or BENCH/SITE on another bench (--db-site)",
        "HOST": "a hostname or IP of an external server",
        "PORT": "a TCP port number",
        "URL": "a connection URL, e.g. redis://host:6379/0",
        "PATH": "a filesystem path, on the host or inside a container",
        "REPO[:TAG]": "a docker image reference: a repository, optionally with a tag",
        "SRC[:DEST]": "a host path, optionally renamed at the destination",
        "SIZE": "a size with a unit, e.g. 500K or 10M",
        "SECONDS": "a duration in seconds",
        "N": "a plain count",
        "CODE": "an HTTP status code",
        "LEVEL": "a log level: debug, info, warning or error",
        "PYVER": "a Python version or version range",
        "NODEVER": "a Node.js version or version range",
        "IP": "a single IP address",
        "IP[/CIDR]": "an IP address, optionally with a CIDR mask",
        "ROUTE": "a URL path the bench serves, not a filesystem path",
        "HEADER": "an HTTP header name",
        "SERVICE": "a compose service name (frappe, nginx, redis-cache, ...)",
        "FIELD...": "a --json result key to keep, comma-joined (name,status)",
        "note": "'all' is an address value, never a flag",
    },
    "nouns": (
        "A bench is a container stack serving sites; each site answers on a primary domain plus "
        "alias domains. mariadb and the proxy are services shared by every bench on the host. "
        "Runtime is 'mount' (editable) or 'image' (baked; changed with `fmx switch`)."
    ),
    "flag_conventions": [
        "--yes/-y answers a confirmation prompt; never expands what a command does",
        "a decision that changes behaviour gets its own named flag, never --yes alone",
        "--force selects a stronger action; never skips a question",
        "--dry-run prints the plan and changes nothing you would have to undo: no container, image, volume, network, bench or config file. Exit 0, never prompts. It still RUNS, so it writes fmx's own log under ~/frappe and takes the host lock while it reads",
        "--json implies --non-interactive: a command that would confirm refuses instead",
        "exit answers 'did the thing happen', not 'did anything go wrong'",
    ],
    # An interrupt exits 130 everywhere now, `fmx ngrok` included -- its tunnel runs until
    # stopped, so a Ctrl-C there is the same "stopped, not broken" answer as anywhere else.
    "exit_codes": {
        "0": "done",
        "1": "fmx tried and could not",
        "2": "the command line was wrong, including an address naming a bench that is not there",
        "130": "interrupted (Ctrl-C or Ctrl-D), on every command, including fmx ngrok",
        "143": "killed with SIGTERM; the --events json stream is sealed before fmx goes",
    },
    "home": "~/frappe, moved with FMX_HOME (FRAPPE_MANAGER_HOME is the older spelling and still works); fmx's log is logs/fm.log under it; no command renders it",
    "channels": {
        "--events json": "the run, as it happens: one JSON line per event on stdout, always sealed with a run.finished event -- on success, on failure, and when the run is killed with SIGINT or SIGTERM. A failure arrives as an 'error' event carrying 'exception' and 'next'; the human-readable page a group prints when given no subcommand goes to stderr, so stdout stays parseable",
        "command --json": "the answer: one document on clean stdout",
        "command --dry-run --json": "the plan, BEFORE it happens: what would change, with sizes as raw bytes",
        "kind": "on a DRY-RUN document only, saying which it is: 'plan', or 'config' from fmx create, which resolves a config rather than listing changes. A real result carries none -- ok already says the run finished",
        "details": "on a command's own --json failure document, NOT on an event: a failure carries its own facts there, beside error_type and exit_code, so a switch that could not finish says whether the bench is parked and what it is running now. The event stream names the class in 'exception' instead",
    },
}


def _changes(name: str) -> bool:
    """Whether running it alters the host. A reader is safe to call speculatively; a verb is not,
    which is the first thing an agent has to know about a command it just discovered."""
    return name not in READERS


def _annotation(param: Parameter) -> Any:
    """The parameter's resolved Python type.

    `bare_type()` is the obvious API and the wrong one: for some parameters it hands back the
    annotation's STRING ("FMBenchEnvType"), which fails every `issubclass` test silently and
    reports an enum as free text. `type_descriptor.annotation` is always the resolved object.
    """
    descriptor = getattr(param, "type_descriptor", None)
    annotation = getattr(descriptor, "annotation", None)
    return annotation if annotation is not None else param.bare_type()


def _choices(annotation: Any) -> list[str] | None:
    """The closed set of words a parameter accepts, however it was declared.

    An `Enum` subclass and a `Literal[...]` are the same promise to a caller and have to read
    the same in the catalogue: a wrapper generated from free-text `string` would accept a value
    the CLI rejects, which is the failure the machine-readable surface exists to prevent.
    """
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return [str(member.value) for member in annotation]
    if get_origin(annotation) is Literal:
        return [str(arg) for arg in get_args(annotation)]
    return None


def _schema_type(param: Parameter) -> dict[str, Any]:
    # typer 0.29 dropped `Parameter.type`: it validates through pydantic and carries the
    # annotation instead.
    bare = _annotation(param)
    origin = get_origin(bare)
    choices = _choices(bare)
    if choices is not None:
        return {"enum": choices}
    if origin in (list, tuple, set) or getattr(param, "multiple", False) or isinstance(param.default, list):
        member_choices = next((_choices(arg) for arg in get_args(bare) if _choices(arg)), None)
        items = {"enum": member_choices} if member_choices else {"type": "string"}
        return {"type": "array", "items": items}
    # bool before int: `issubclass(bool, int)` is True, so the int branch would swallow every flag.
    if bare is bool or getattr(param, "is_flag", False):
        return {"type": "boolean"}
    if bare is int:
        return {"type": "integer"}
    return {"type": "string"}


def _property(param: Parameter) -> tuple[str, dict[str, Any]]:
    names = [name for name in param.opts if name.startswith("--")] or list(param.opts)
    key = names[0].lstrip("-")
    entry: dict[str, Any] = _schema_type(param)
    help_text = getattr(param, "help", None)
    if help_text:
        entry["description"] = help_text
    if param.metavar:
        entry["hint"] = param.metavar
    if param.default not in (None, False, [], ()):
        entry["default"] = param.default
    if len(names) > 1:
        entry["aliases"] = names[1:]
    entry["flag"] = names[0] if names[0].startswith("--") else None
    if entry["flag"] is None:
        del entry["flag"]
    return key, entry


def _examples(command: Command) -> list[dict[str, str]]:
    """With the placeholders filled: `{benchname}` is a template for the rendered help, and a
    caller copying an example needs the line it would actually type."""
    found = []
    for ex in getattr(command.callback, "_typer_examples", []) or []:
        argv, detail = ex.code, ex.detail or ""
        # Both, not just argv: a `{benchname}` left in the prose reaches the reader as a literal
        # brace, and a catalogue entry naming a bench that does not exist is worse than no prose.
        for name, value in (ex.vars or {}).items():
            argv = argv.replace("{" + name + "}", value)
            detail = detail.replace("{" + name + "}", value)
        found.append({"title": ex.desc, "argv": argv, "detail": detail or None})
    return found


def _input_schema(command: Command) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in command.params:
        if param.name == "help" or (not param.expose_value and param.is_eager):
            continue
        key, entry = _property(param)
        properties[key] = entry
        if getattr(param, "required", False):
            required.append(key)
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def entry(command: Command, name: str) -> dict[str, Any]:
    """One command, in full."""
    flags = {opt for param in command.params for opt in param.opts}
    return {
        "name": name,
        "summary": _summary(command),
        "description": (command.help or "").strip(),
        "changes": _changes(name),
        "json": "--json" in flags,
        "input_schema": _input_schema(command),
        "examples": _examples(command),
    }


def walk(group: Command, prefix: str = "") -> list[tuple[str, Command]]:
    """Every leaf command under `group`, named as it is typed."""
    found: list[tuple[str, Command]] = []
    children = getattr(group, "commands", None)
    if not children:
        return [(prefix, group)] if prefix else []
    for child_name, child in children.items():
        name = f"{prefix} {child_name}".strip()
        if getattr(child, "commands", None):
            found.extend(walk(child, name))
        else:
            found.append((name, child))
    return found


def every_command(group: Command) -> list[Command]:
    """Groups included, unlike `walk`: a reader asking what the CLI ACCEPTS needs the options
    declared on the groups too, which no leaf repeats."""
    found = [group]
    for child in (getattr(group, "commands", None) or {}).values():
        found.extend(every_command(child))
    return found


def index(group: Command, prefix: str = "") -> list[dict[str, Any]]:
    """Name, summary and the two facts an agent needs to choose: does it change anything, and
    does it answer as data."""
    rows = []
    for name, command in walk(group, prefix):
        flags = {opt for param in command.params for opt in param.opts}
        rows.append(
            {
                "name": name,
                "summary": _summary(command),
                "changes": _changes(name),
                "json": "--json" in flags,
            }
        )
    return rows


def resolve(group: Command, path: list[str]) -> Command | None:
    current: Command = group
    for part in path:
        children = getattr(current, "commands", None)
        if not children or part not in children:
            return None
        current = children[part]
    return current


def catalog(group: Command, path: list[str]) -> dict[str, Any] | None:
    """The whole index for an empty path, one command for a leaf, a group's own commands for a
    group. None when the path names nothing, which the caller reports as a usage error."""
    if not path:
        # The ROOT's own options travel with the index: they are declared on no command, so an
        # agent reading only this had no way to learn `--events`, `--log-level` or `-v` and went
        # back to the rendered help page to find them -- the one thing the catalogue exists to
        # stop. `concepts` is the same idea one level up: rules above any single command that no
        # command's own schema states.
        return {
            "commands": index(group),
            "global_options": _input_schema(group)["properties"],
            "concepts": CONCEPTS,
        }
    target = resolve(group, path)
    if target is None:
        return None
    name = " ".join(path)
    if getattr(target, "commands", None):
        return {
            "name": name,
            "summary": _summary(target),
            "options": _input_schema(target)["properties"],
            "commands": index(target, name),
        }
    return entry(target, name)
