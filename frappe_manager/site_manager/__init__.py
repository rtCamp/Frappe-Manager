import json
from functools import cache
from importlib.resources import files

__all__ = [
    "NON_BASH_SUPPORTED_SERVICES",
    "get_vscode_launch_json",
    "get_vscode_settings_json",
    "get_vscode_tasks_json",
    "get_zed_debug_json",
]


def _load_vscode_template(filename: str) -> dict:
    # importlib.resources + json parsing on every `fm` invocation was measurable; these are
    # only needed by the `fm code` devtools path, so loading is deferred to first use.
    templates = files("frappe_manager.templates.vscode")
    return json.loads((templates / filename).read_text())


@cache
def get_vscode_launch_json() -> dict:
    return _load_vscode_template("launch.json")


@cache
def get_vscode_tasks_json() -> dict:
    return _load_vscode_template("tasks.json")


@cache
def get_vscode_settings_json() -> dict:
    return _load_vscode_template("settings.json")


@cache
def get_zed_debug_json() -> list:
    """Zed reads `.vscode/launch.json` only when no `.zed/debug.json` exists, so writing this
    takes the debug list over on a bench that has both."""
    return json.loads((files("frappe_manager.templates.zed") / "debug.json").read_text())


NON_BASH_SUPPORTED_SERVICES = ["redis-cache", "redis-queue", "adminer", "mailpit"]
