import grp
import importlib
import importlib.resources as pkg_resources
import importlib.util
import json
import os
import re
import secrets
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from io import StringIO
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.backends import default_backend

# Capture-only: `rich_object_to_string` renders a rich object into a StringIO so the file log can
# hold a table as plain text. It never writes to a terminal, which is what the ban protects.
from rich.console import Console  # noqa: TID251
from rich.traceback import Traceback

from frappe_manager import CLI_DEFAULT_DELIMETER, CLI_SITE_NAME_DELIMETER
from frappe_manager.docker import DOCKER_LINE_NOISE
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.logger import get_logger
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.utils.atomic_write import write_text_atomic
from frappe_manager.utils.docker import run_command_with_exit_code

logger = get_logger(component="helpers")


# Every option whose VALUE is a secret. fm.log is a support artifact operators paste into issues,
# so the invocation line must not be where a token or a database password leaks. Matched on the
# option NAME, not on the value's shape: a password can look like anything.
#
# `tests/unit/utils/test_redact_argv.py` walks the live CLI and fails if a value-taking option
# whose name contains token/pass/secret/key/cred is missing here, so this list cannot drift
# behind a newly added flag -- which is exactly how `--api-token` leaked a Cloudflare token.
# `--key` is deliberately absent: it names a PEM file PATH, and the path is worth keeping.
SECRET_OPTIONS = frozenset(
    {
        "--admin-pass",
        "--api-key",
        "--api-token",
        "--auth-token",
        "--db-admin-password",
        "--db-password",
        "--encryption-key",
        "--github-token",
        "--license-key",
        "--password",
        # `fm ngrok -t` is the one short alias of a secret-taking option; the drift test below
        # checks aliases too, so a new one cannot slip in unredacted.
        "-t",
        # Flags of the tools fm SHELLS OUT TO. fm logs the argv it runs, so `bench reinstall
        # --admin-password ... --db-root-password ...` wrote both into fm.log in cleartext. The
        # drift test cannot see these -- they belong to bench, not to fm's Typer app -- so they
        # are listed by hand.
        "--admin-password",
        "--db-root-password",
        "--mariadb-root-password",
    }
)


def strip_url_credentials(url: str) -> str:
    """``https://TOKEN@github.com/org/repo`` -> ``https://github.com/org/repo``.

    Everything before the last `@` in the authority is the credential. Returns the input
    unchanged when there is none, and when the string is not a URL at all (`git@github.com:org/repo`
    is scp syntax, where the `@` separates a USERNAME, not a secret).
    """
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    authority, slash, path = rest.partition("/")
    if "@" not in authority:
        return url
    _credential, _, host = authority.rpartition("@")
    return f"{scheme}://{host}{slash}{path}"


_URL_CREDENTIAL_RE = re.compile(r"(?P<scheme>[a-z][a-z0-9+.\-]*://)[^/\s@]*@")


def redact_credentials_in_text(text: str) -> str:
    """Strip credentials from any URL embedded in free text.

    For messages fm did not compose: a GitPython error quotes the whole git command line, so the
    token-bearing clone URL rides into the log inside the exception string.
    """
    return _URL_CREDENTIAL_RE.sub(lambda m: m.group("scheme"), text)

def redact_argv(argv: list[str]) -> str:
    """The command line as typed, with secret option VALUES replaced.

    Both spellings: `--db-password x` and `--db-password=x`. A bare `-` is kept, since it names
    stdin rather than carrying the secret.
    """
    parts: list[str] = []
    redact_next = False
    for arg in argv:
        if redact_next:
            parts.append(arg if arg == "-" else "***")
            redact_next = False
            continue
        name, sep, _ = arg.partition("=")
        if sep and name in SECRET_OPTIONS:
            parts.append(f"{name}=***")
            continue
        parts.append(arg)
        redact_next = arg in SECRET_OPTIONS
    return " ".join(parts)


_SECRET_FLAG_IN_TEXT_RE = re.compile(
    r"(?<!\S)(?P<flag>" + "|".join(re.escape(o) for o in sorted(SECRET_OPTIONS, key=len, reverse=True)) + r")"
    r"(?P<sep>[=\s]+)(?P<value>'[^']*'|\"[^\"]*\"|\S+)"
)

# Clients that take their password from the ENVIRONMENT rather than a flag, which is the safer
# choice -- it keeps the value off the container's process listing -- but fm builds the prefix
# inside a command STRING it then logs, so the flag-name scan below walks straight past
# `MYSQL_PWD=<value>`. Measured: 16 copies of an external server's admin password in fm.log from
# one `fm create` against it.
_SECRET_ENV_IN_TEXT_RE = re.compile(r"(?<!\S)(?P<name>MYSQL_PWD|PGPASSWORD|MARIADB_PWD)=(?P<value>'[^']*'|\"[^\"]*\"|\S+)")


def redact_command_line(argv: list[str]) -> str:
    """A command line for the log, with secret flag values replaced wherever they appear.

    `redact_argv` only sees whole argv ELEMENTS, and fm often hands docker one element holding a
    whole shell command: `compose exec frappe "bench --site x reinstall --admin-password s3cret"`.
    The flag is inside that string, so an element-wise scan walks straight past it. This runs over
    the joined text as well, which catches both shapes.
    """
    redacted = _SECRET_FLAG_IN_TEXT_RE.sub(
        lambda m: f"{m.group('flag')}{m.group('sep')}***" if m.group("value") != "-" else m.group(0),
        redact_argv(argv),
    )
    return _SECRET_ENV_IN_TEXT_RE.sub(lambda m: f"{m.group('name')}=***", redacted)

def remove_zombie_subprocess_process(process):
    """
    This function iterates over a list of process IDs and terminates each process.

    Args:
        process (list): A list of process IDs to be terminated.

    Returns:
        None
    """
    if process:
        logger.cleanup(f"PROCESS: USED PROCESS {process}")

        import psutil

        for pid in process:
            try:
                process = psutil.Process(pid)
                process.terminate()
                logger.cleanup(f"Terminated Process {process.cmdline}:{pid}")
            except psutil.NoSuchProcess:
                logger.cleanup(f"{pid} Process not found")
            except psutil.AccessDenied:
                logger.cleanup(f"{pid} Permission denied")



def get_current_fm_version():
    """
    Get the current version of the frappe-manager package.

    Returns:
        str: The current version of the frappe-manager package.
    """
    from frappe_manager.__about__ import __version__

    return __version__


def get_docker_image_tag():
    """
    Get the Docker image tag to use based on FM version.

    Returns version with 'v' prefix for Docker image tags.
    Examples:
        - '0.19.0' -> 'v0.19.0'
        - '0.19.1.dev0' -> 'v0.19.1.dev0'
        - '0.20.0.dev1' -> 'v0.20.0.dev1'

    Environment variable FM_DOCKER_IMAGE_TAG can override for testing.

    Returns:
        str: The Docker image tag (e.g., 'v0.19.0' or 'v0.19.1.dev0').
    """
    import os

    if override_tag := os.getenv("FM_DOCKER_IMAGE_TAG"):
        return override_tag

    version = get_current_fm_version()

    if not version.startswith("v"):
        return f"v{version}"

    return version


@lru_cache(maxsize=1)
def upstream_images() -> dict[str, str]:
    """``{service: reference}`` from ``templates/compose.images.yml``, the one place an upstream
    image is pinned. Read, never written: dependabot owns that file's digests.
    """
    from ruamel.yaml import YAML

    path = get_template_path("compose.images.yml")
    document = YAML(typ="safe").load(path.read_text())
    return {service: spec["image"] for service, spec in document["services"].items()}


def fm_image(component: str) -> str:
    """Reference for one of fm's OWN images (``frappe`` or ``nginx``), at this fm's tag."""
    from frappe_manager import FM_IMAGE_PREFIX

    return f"{FM_IMAGE_PREFIX}-{component}:{get_docker_image_tag()}"



def represent_null_empty(string_null):
    """
    Replaces the string "null" with an empty string.

    Args:
        string_null (str): The input string.

    Returns:
        str: The modified string with "null" replaced by an empty string.
    """
    return string_null.replace("null", "")


def get_container_name_prefix(site_name):
    """
    Returns the container name prefix by removing dots from the site name.

    Args:
        site_name (str): The name of the site.

    Returns:
        str: The container name prefix.
    """
    return "fm" + CLI_DEFAULT_DELIMETER + site_name.replace(".", CLI_SITE_NAME_DELIMETER)


def get_redis_cache_addr(container_prefix: str) -> tuple[str, int]:
    return f"{container_prefix}{CLI_DEFAULT_DELIMETER}redis-cache", 6379


def get_redis_queue_addr(container_prefix: str) -> tuple[str, int]:
    return f"{container_prefix}{CLI_DEFAULT_DELIMETER}redis-queue", 6379


def get_bench_connection_config(
    container_prefix: str, redis_cache: str | None = None, redis_queue: str | None = None
) -> dict:
    """
    Mint the bench-wide keys of `common_site_config.json`.

    The database is per site and redis is per bench, which is why no `db_host`/`db_port` is minted
    here. `bench worker` and `bench schedule` run with no `--site`, so `common_site_config.json` is
    the only config those processes ever see and redis has to live in it. Nothing connects to the
    database without a site in hand, so the endpoint belongs in `sites/<site>/site_config.json`.

    Args:
        container_prefix: Container name prefix, used to derive the fm-managed redis addresses.
        redis_cache: External cache URL; when absent the per-bench redis-cache container is used.
        redis_queue: External queue URL; when absent the per-bench redis-queue container is used.
    """
    if redis_cache is None:
        cache_host, cache_port = get_redis_cache_addr(container_prefix)
        redis_cache = f"redis://{cache_host}:{cache_port}"

    if redis_queue is None:
        queue_host, queue_port = get_redis_queue_addr(container_prefix)
        redis_queue = f"redis://{queue_host}:{queue_port}"

    return {
        "bench_id": "workspace-frappe-bench",
        "redis_cache": redis_cache,
        "redis_queue": redis_queue,
        # frappe v16's realtime reads `redis_queue` (node_utils.js `get_redis_subscriber(kind =
        # "redis_queue")`), never this key, but bench tooling still expects it present. Pointing it
        # at the cache made the three keys disagree with each other and with --redis-queue's help.
        "redis_socketio": redis_queue,
    }


def random_password_generate(password_length=13, symbols=False):
    symbols = "!@%_-+?"

    generated_password = secrets.token_urlsafe(password_length)

    if symbols:
        password = "".join(c if secrets.choice([True, False]) else secrets.choice(symbols) for c in generated_password)
        return password

    return generated_password


def get_unix_groups():
    groups = {}
    for group_entry in grp.getgrall():
        group_name = group_entry.gr_name
        groups[group_name] = group_entry.gr_gid
    return groups


def _running_from_uv_tool() -> bool:
    """True when this interpreter is a ``uv tool install`` venv.

    fm's own installer (scripts/install.sh) uses ``uv tool install``, and those venvs are not
    pip-seeded, so ``python -m pip install`` cannot work there.
    """
    exe = Path(sys.executable)
    tool_dir = os.environ.get("UV_TOOL_DIR")
    if tool_dir:
        try:
            if exe.is_relative_to(Path(tool_dir).expanduser()):
                return True
        except (OSError, ValueError):
            pass
    parts = exe.parts
    return any(parts[i : i + 2] == ("uv", "tools") for i in range(len(parts) - 1))


def build_install_package_command(package_name: str, version: str) -> list[str]:
    """The argv that can actually reinstall ``package_name`` on THIS installation.

    Raises ``FrappeManagerException`` when neither installer is usable, naming the manual command.
    """
    if _running_from_uv_tool() or importlib.util.find_spec("pip") is None:
        uv = shutil.which("uv")
        if uv:
            return [uv, "tool", "install", "--force", f"{package_name}=={version}"]
        if importlib.util.find_spec("pip") is None:
            raise FrappeManagerException(
                f"Cannot update automatically: this fmx was installed with 'uv tool install' and 'uv' is not on PATH. "
                f"Install it (https://docs.astral.sh/uv/) and run: uv tool install --force {package_name}=={version}"
            )
    return [sys.executable, "-m", "pip", "install", f"{package_name}=={version}"]


def install_package(package_name, version):
    output_lines = run_command_with_exit_code(
        build_install_package_command(package_name, version),
        stream=True,
    )
    output = get_global_output_handler()
    output.live_lines(output_lines, line_filters=DOCKER_LINE_NOISE)


def create_class_from_dict(class_name, attributes_dict):
    """
    Dynamically creates a class with properties based on the provided attributes dictionary.

    Parameters:
    class_name (str): The name of the class to be created.
    attributes_dict (dict): A dictionary where keys are the names of the properties and values are their default values.

    Returns:
    A new class with the specified properties and their default values.
    """
    return type(class_name, (object,), attributes_dict)


def create_symlink(source: Path, dest: Path):
    """
    Create a symbolic link pointing from dest to source.

    Parameters:
    - source (str): The source path that the symlink will point to.
    - dest (str): The destination path where the symlink will be created.

    Note: The function will overwrite the destination if a symlink already exists there.
    """

    if dest.exists() or dest.is_symlink():
        dest.unlink()

    dest.symlink_to(source)


def get_template_path(file_name: str, template_dir: str = "templates") -> Path:
    """
    Get the file path of a template.

    Args:
        file_name (str): The name of the template file.
        template_directory (str, optional): The directory where the templates are located. Defaults to "templates".

    Returns:
        Optional[str]: The file path of the template, or None if the template is not found.
    """
    template_path: str = f"{template_dir}/{file_name}"
    return get_frappe_manager_own_files(template_path)


def get_frappe_manager_own_files(file_path: str):
    return Path(str(pkg_resources.files("frappe_manager").joinpath(file_path)))


def rich_object_to_string(obj) -> str:
    """Render a rich object to plain text.

    The console carries fm's theme. Without it any `fm.*` style in the object raises
    "Failed to get style 'fm.muted'; unable to parse 'fm.muted' as color", and because this is used
    to format the stdout/stderr panels of a FAILED subprocess, that error replaced the output the
    operator needed in order to see why the command failed.
    """
    from frappe_manager.output_manager.theme import build_theme

    capture_buffer = StringIO()

    fake_console = Console(force_terminal=False, file=capture_buffer, theme=build_theme())
    fake_console.print(obj, crop=False, overflow="ignore")

    captured_str = capture_buffer.getvalue()
    capture_buffer.close()
    return captured_str


_SECRET_ATTR_RE = re.compile(
    r"(?P<name>[\"']?\w*(?:token|password|passwd|secret|api_key|license_key|admin_pass|encryption_key)\w*[\"']?)"
    r"(?P<sep>\s*[=:]\s*)"
    # Quoted first so a quoted value is taken whole; the bare alternative is one run of
    # non-space, which is what a printed credential looks like (`password: hunter2`).
    r"(?P<value>\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)


def _mask_secret_value(match: "re.Match[str]") -> str:
    value = match.group("value")
    quote = value[0] if value[:1] in ("'", '"') else ""
    return f"{match.group('name')}{match.group('sep')}{quote}***{quote}"


def redact_secrets_in_text(text: str) -> str:
    """Mask credentials in text fm did not compose, or printed for a human: URL credentials and
    `name = value` pairs, quoted or bare.

    Deliberately over-eager on the bare form: masking a non-secret in a log costs a reader one
    lookup, leaking a real one costs a rotation.
    """
    return _SECRET_ATTR_RE.sub(_mask_secret_value, redact_credentials_in_text(text))


def capture_and_format_exception(traceback_max_frames: int = 100) -> str:
    """Capture the current exception and return a formatted traceback string.

    `show_locals` is what makes an fm traceback worth reading, and also what put a Cloudflare
    token in fm.log: the rendered frame included the loaded FMConfigManager, so ANY later error
    on the host re-printed the stored credential. Locals are kept and the rendered text is
    masked, because fm.log is a file operators paste into issues.
    """

    exc_type, exc_value, exc_traceback = sys.exc_info()

    traceback = Traceback.from_exception(
        exc_type,
        exc_value,
        exc_traceback,
        show_locals=True,
        max_frames=traceback_max_frames,
    )

    return redact_secrets_in_text(rich_object_to_string(traceback))


def pluralise(singular, count):
    return "{} {}{}".format(count, singular, "" if count == 1 else "s")


def format_ssl_certificate_time_remaining(expiry_date: datetime) -> str:
    """The magnitude of time between now and `expiry_date`, as 'N days N hours N mins'.

    A past `expiry_date` (the certificate already expired) is reported as the same magnitude with
    'ago' appended, e.g. 'expired 65 days 0 hours 0 mins ago', rather than the signed timedelta's
    raw negative day count ('expired -65 days ...'), which every caller that reports an expiry
    (dev/letsencrypt renewal-due messages, custom-certificate expiry, `fm info`'s SSL card) would
    otherwise surface verbatim to the operator.
    """
    today_date = datetime.now(expiry_date.tzinfo)
    time_remaining = expiry_date - today_date
    expired = time_remaining.total_seconds() < 0
    magnitude = -time_remaining if expired else time_remaining

    day_count = magnitude.days
    seconds_per_minute = 60
    seconds_per_hour = seconds_per_minute * 60
    seconds_unaccounted_for = magnitude.seconds

    hours = int(seconds_unaccounted_for / seconds_per_hour)
    seconds_unaccounted_for -= hours * seconds_per_hour

    minutes = int(seconds_unaccounted_for / seconds_per_minute)

    text = "{} {} {}".format(pluralise("day", day_count), pluralise("hour", hours), pluralise("min", minutes))
    return f"{text} ago" if expired else text


def format_short_timestamp(iso: str) -> str:
    """ISO timestamp -> 'D Mon HH:MM' (e.g. '1 Dec 22:10'; raw string on parse failure).

    Shared by `fm info`'s "paused by you" row and `fm jobs pause`'s "already paused" message, so
    the two cannot drift onto different formats for the same fact.
    """
    try:
        dt = datetime.fromisoformat(str(iso))
    except (ValueError, TypeError):
        return str(iso)
    return f"{dt.day} {dt.strftime('%b %H:%M')}"


def get_certificate_expiry_date(fullchain_path: Path) -> datetime:
    cert_content = fullchain_path.read_bytes()
    cert = x509.load_pem_x509_certificate(cert_content, default_backend())
    if hasattr(cert, "not_valid_after_utc"):
        expiry_date: datetime = cert.not_valid_after_utc
    else:
        expiry_date: datetime = cert.not_valid_after
    return expiry_date


def save_dict_to_file(config: dict, json_file_path: Path):
    """Merge `config` onto whatever is already at `json_file_path`, atomically.

    `common_site_config.json` and `site_config.json` are read as authoritative by every
    container in the bench (frappe, workers, socketio, schedule), so the old `open(path, "w")`
    truncate-then-write left a corrupt, half-written file at the real path on a full disk or a
    crash mid-write -- every one of those containers then reads garbage, and nothing in fm
    reports an error. `write_text_atomic` writes the new content beside the target and
    `os.replace`s it in, so a reader always sees either the old file whole or the new one whole.

    Args:
        config (dict): A dictionary containing the key-value pairs.
    """
    with open(json_file_path) as f:
        final_config = json.load(f)
    for key, value in config.items():
        final_config[key] = value
    write_text_atomic(json_file_path, json.dumps(final_config))


@dataclass(frozen=True)
class ImageRef:
    """A parsed ``[domain[:port]/]path[:tag][@digest]`` docker image reference.

    The one place fm decomposes an image reference. Every caller that used to
    re-derive an answer with its own ``rpartition``/``split`` (domain, tag
    presence, digest presence, the reference minus its tag) now asks ``ImageRef``
    instead, so every site agrees on the same parse.

    Field names follow docker's own ``distribution/reference`` grammar and its
    ``Domain()``/``Path()``/``Name()``/``Tag()``/``Digest()`` accessors:
    ``reference := name [":" tag] ["@" digest]``, ``name := [domain "/"] path``.

    ``domain`` is the explicit host this reference names, or ``None`` when it
    names none (use ``normalized_domain`` for the docker-default-applied form).
    ``path`` is the repository path alone: no domain, tag, or digest. ``tag``
    and ``digest`` are ``None`` when absent; a reference may carry both at once
    (``name:tag@sha256:...``), tag first then digest, which is docker's own order.
    """

    domain: str | None
    path: str
    tag: str | None
    digest: str | None

    @classmethod
    def parse(cls, image_ref: str) -> "ImageRef":
        """Split ``image_ref`` the way docker does, in the order docker's own grammar
        requires: the digest first (``@`` always trails everything else, if present
        at all), then the domain -- the first ``/``-separated segment counts as a
        host only when it contains a ``.`` or a ``:``, or is exactly ``localhost``;
        every other reference is a Docker Hub name with no explicit domain -- then
        the tag, which like the digest can only attach to the LAST path segment,
        never to a domain ``host:port``.
        """
        without_digest, has_digest, digest = image_ref.partition("@")
        digest = digest if has_digest else None

        domain = None
        rest = without_digest
        if "/" in without_digest:
            first, remainder = without_digest.split("/", 1)
            if "." in first or ":" in first or first == "localhost":
                domain = first
                rest = remainder

        head, sep, last = rest.rpartition("/")
        if ":" in last:
            last, _, tag = last.rpartition(":")
        else:
            tag = None
        path = f"{head}/{last}" if sep else last

        return cls(domain=domain, path=path, tag=tag, digest=digest)

    @property
    def has_tag(self) -> bool:
        """True when the reference names an explicit ``:tag``."""
        return self.tag is not None

    @property
    def is_digest_pinned(self) -> bool:
        """True when the reference names an explicit ``@digest``."""
        return self.digest is not None

    @property
    def is_pinned(self) -> bool:
        """True when the reference is pinned to something specific, tag or digest or both.

        The opposite of a floating repository, which docker resolves to whatever
        ``latest`` happens to mean on the day it is pulled.
        """
        return self.has_tag or self.is_digest_pinned

    @property
    def normalized_domain(self) -> str:
        """The domain this reference pulls from, defaulting to ``docker.io`` like docker's own
        ``ParseNormalizedNamed`` does. Distinct from ``domain``: a bare ``app`` (``domain`` is
        ``None``) is a different, local-image-eligible reference from an explicit
        ``docker.io/library/app``, and this accessor deliberately erases that difference for
        callers that only care where a pull would land.
        """
        return self.domain or "docker.io"

    @property
    def name(self) -> str:
        """The reference minus its tag and digest: ``domain/path``, or just ``path`` with none.

        Docker's own ``Name()``: the domain, when present, folded together with the path.
        """
        return f"{self.domain}/{self.path}" if self.domain else self.path


def has_explicit_tag(image_ref: str) -> bool:
    """True when ``image_ref`` carries an explicit ``:tag`` in its final path segment.

    Delegates to ``ImageRef.parse``. A digest reference (``repo@sha256:...``) also
    puts a colon in that segment, but names a content hash, not a tag, so this is
    False for a bare digest even though the raw text contains a colon there.
    """
    return ImageRef.parse(image_ref).has_tag


def is_digest_pinned(image_ref: str) -> bool:
    """True when ``image_ref`` carries an explicit ``@digest``."""
    return ImageRef.parse(image_ref).is_digest_pinned
