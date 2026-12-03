"""Marker for a datadir moved aside mid-rollback, read by both the migration that moves it and
every ordinary engine start (`ServicesManager`). A bind-mounted datadir path left briefly empty
gets an empty database created over it by whichever process starts the container first, so the
two sides share one file instead of each guessing the other's state.
"""

import json
from dataclasses import dataclass
from pathlib import Path

DATADIR_PARKED_MARKER_NAME = "mariadb-datadir-parked.json"


@dataclass
class ParkedDatadirMarker:
    engine: str
    parked_to: str


def marker_path(services_dir: Path) -> Path:
    return services_dir / DATADIR_PARKED_MARKER_NAME


def write_marker(services_dir: Path, *, engine: str, parked_to: Path) -> None:
    marker_path(services_dir).write_text(json.dumps({"engine": engine, "parked_to": str(parked_to)}))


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
