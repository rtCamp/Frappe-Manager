"""Marker for a datadir moved aside mid-rollback, read by both the migration that moves it and
every ordinary engine start (`ServicesManager`). A bind-mounted datadir path left briefly empty
gets an empty database created over it by whichever process starts the container first, so the
two sides share one file instead of each guessing the other's state.
"""

import json
from dataclasses import dataclass
from pathlib import Path

from frappe_manager.utils.atomic_write import write_text_atomic

DATADIR_PARKED_MARKER_NAME = "mariadb-datadir-parked.json"


@dataclass
class ParkedDatadirMarker:
    engine: str
    parked_to: str


def marker_path(services_dir: Path) -> Path:
    return services_dir / DATADIR_PARKED_MARKER_NAME


def write_marker(services_dir: Path, *, engine: str, parked_to: Path) -> None:
    """Write the park marker atomically, then read it straight back before returning.

    An absent marker fails OPEN -- `_refuse_if_datadir_parked` sees nothing and waves the start
    through -- which is exactly the gap this marker exists to cover, so a write that merely
    didn't raise is not enough evidence it landed. Raising here, before the caller moves any data,
    is what makes that caller refuse to park rather than park unguarded: every call site puts the
    move inside its own `try` AFTER this one.
    """
    path = marker_path(services_dir)
    want = ParkedDatadirMarker(engine=engine, parked_to=str(parked_to))
    write_text_atomic(path, json.dumps({"engine": want.engine, "parked_to": want.parked_to}))
    if read_marker(services_dir) != want:
        raise OSError(f"Park marker at {path} did not read back after being written; refusing to park.")


def read_marker(services_dir: Path) -> ParkedDatadirMarker | None:
    path = marker_path(services_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        # Unreadable is treated as parked, not absent: a corrupt marker must still refuse an
        # engine start rather than silently waving one through over a possible gap.
        return ParkedDatadirMarker(engine="mariadb", parked_to="(marker unreadable)")
    return ParkedDatadirMarker(engine=data.get("engine", "mariadb"), parked_to=data.get("parked_to", ""))


def clear_marker(services_dir: Path) -> None:
    marker_path(services_dir).unlink(missing_ok=True)
