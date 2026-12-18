"""Shared state transition behind `fm telemetry enable` / `fm telemetry disable`.

Both verbs are the same three writes in a different order of intent, so they live together:
record the wanted state in `bench_config.toml`, re-render the compose (the frappe service's
environment is what the web wrapper reads at boot), refresh the supervisor-side files, then
recreate the frappe container -- and ONLY the frappe container.

NewRelic env (`NEWRELIC_ENABLED`/`NEWRELIC_LICENSE_KEY`) lives on the `frappe` service alone
(`BenchConfig.export_to_compose_inputs`) and is read by nothing but `fm-web-server.sh`, which is
wired to the `frappe-web` supervisor program only; the RQ worker and schedule programs run
`bench worker`/`bench schedule` directly and never see it. So nothing else needs recreating for
this change to take effect, and a from-scratch converge of the rest of the stack -- nginx,
socketio, schedule, and the whole separate workers project -- used to run alongside it unforced.
Unforced still recreates whatever had actually drifted, workers included, with no drain: a
background job mid-run on a worker container that happened to be stale died for an `fm telemetry
enable` that never touched workers on purpose (B4). Other drift is somebody else's job to
report and fix -- the leftovers check every bench command already runs, and `fmx restart BENCH
--recreate`, which drains before it recreates.

The frappe recreate is not optional and not a restart: a container keeps the environment it
was created with, so `docker restart` would re-run the old `NEWRELIC_ENABLED` and report
success while changing nothing.
"""

import configparser

import typer

from frappe_manager.output_manager import spinner
from frappe_manager.site_manager.bench_config import NewRelicConfig, TelemetryConfig
from frappe_manager.site_manager.modules.telemetry_state import telemetry_state
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.site import host_bench_dir


def newrelic_state(bench: Bench) -> NewRelicConfig | None:
    """The bench's recorded NewRelic config, or None when it has never been configured."""
    return bench.bench_config.get_telemetry_config("newrelic")


def describe_newrelic(bench: Bench) -> tuple[bool, bool]:
    """`(enabled, has_key)` — the two halves that must BOTH hold for the agent to run.

    Kept as a pair because "enabled with no key" is a real recorded state that does not
    monitor anything: the exporter only emits the env vars when both are set, so the wrapper
    falls back to plain gunicorn. Reporting it as simply "enabled" would be a lie.
    """
    # Delegates: `fm info` reports the same pair, and two derivations of "is this bench reporting"
    # would drift the moment one of them learned about a second provider.
    return telemetry_state(bench.bench_config, "newrelic")


def read_app_name(bench: Bench) -> str | None:
    """The `app_name` newrelic.ini actually carries, read off the file rather than re-derived
    from the bench name: `_write_newrelic_config` leaves an operator-owned file untouched, so
    fm's own naming convention is not guaranteed to be what is still on disk. None when the file
    is missing or unparsable -- never guessed."""
    path = host_bench_dir(bench.path) / "config" / "newrelic.ini"
    if not path.is_file():
        return None
    parser = configparser.RawConfigParser()
    try:
        parser.read(path)
        return parser.get("newrelic", "app_name", fallback=None)
    except configparser.Error:
        return None


def apply_newrelic(
    bench: Bench,
    output,
    *,
    enabled: bool,
    license_key: str | None = None,
    force_config: bool = False,
) -> None:
    """Write the wanted NewRelic state through to the running web process.

    ``force_config`` only reaches ``newrelic.ini``: the generated file is seeded once and then
    belongs to the operator (agent sampling and tracer thresholds are per-bench tuning), so it
    is preserved across an off/on cycle unless this asks for the template back.
    """
    telemetry = bench.bench_config.telemetry or TelemetryConfig()
    newrelic_config = telemetry.newrelic or NewRelicConfig()

    newrelic_config.enabled = enabled
    if license_key is not None:
        newrelic_config.license_key = license_key

    telemetry.newrelic = newrelic_config
    bench.bench_config.telemetry = telemetry

    # Saved BEFORE the container work: a failed recreate below must not leave bench_config.toml
    # claiming a state that compose and the running container disagree with.
    bench.save_bench_config()
    bench.generate_compose(bench.bench_config.export_to_compose_inputs())
    bench.supervisor.setup_newrelic(bench.path, force=force_config)

    # Recreating a container is the wait here, and this head had no spinner to render into.
    with spinner(output, "Recreating the frappe container"):
        # Force-recreate ONLY frappe: `docker restart` keeps the OLD environment a container was
        # created with, so NEWRELIC_ENABLED would never actually change (see the module docstring).
        # Nothing else is touched here -- not the rest of the main stack, not the workers project --
        # because nothing else reads this env var (module docstring); any OTHER drift is reported
        # and fixed by the leftovers check and `fmx restart --recreate`, not by this command.
        bench.docker_client.compose.up(services=["frappe"], detach=True, force_recreate=True, pull="never")


def require_license_key(bench: Bench, license_key: str | None) -> None:
    """Refuse an enable that would record a monitored-but-keyless bench.

    Raised before anything is written. With no key there is nothing to authenticate to, so
    the exporter emits no env vars and the wrapper runs plain gunicorn: the bench would report
    itself enabled and send nothing.
    """
    _, has_key = describe_newrelic(bench)
    if not license_key and not has_key:
        raise typer.BadParameter("--license-key is required the first time you enable NewRelic.")


def telemetry_result(bench: Bench) -> dict:
    """The bench's current NewRelic state, for `fm telemetry enable`/`disable --json`: the same
    `(enabled, has_key)` pair `fm telemetry status` reports, plus the agent's own `app_name` when
    fm can read it off `newrelic.ini`. `app_name` is left out rather than guessed when the file
    is missing. `license_key` names whether one is recorded, never its value."""
    enabled, has_key = describe_newrelic(bench)
    result: dict = {"bench": bench.name, "enabled": enabled}
    app_name = read_app_name(bench)
    if app_name is not None:
        result["app_name"] = app_name
    result["license_key"] = "recorded" if has_key else "absent"
    return result
