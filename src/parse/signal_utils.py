import inspect
from pathlib import Path
from typing import Any, TypedDict, cast

from sqlmesh.core import constants as sqlmesh_constants
from sqlmesh.core.context import Context
from sqlmesh.core.loader import SqlMeshLoader
from sqlmesh.core.signal import signal
from sqlmesh.utils import sys_path

from src.parse.parse_utils import python_source_span


class SignalLocation(TypedDict):
    path: Path
    line_start: int
    line_end: int


def signal_locations(context: Context) -> dict[str, SignalLocation]:
    locations: dict[str, SignalLocation] = {}
    signals_roots: list[Path] = []
    registered: dict[str, signal] = {}
    for loader in context._loaders:
        if isinstance(loader, SqlMeshLoader):
            signals_roots.append((loader.config_path / sqlmesh_constants.SIGNALS).resolve())
            with sys_path(loader.config_path):
                registered.update(loader._load_signals())
    for name, entry in registered.items():
        func = cast(Any, entry).func
        resolved = Path(inspect.getfile(func)).resolve()
        if any(resolved.is_relative_to(root) for root in signals_roots):
            line_start, line_end = python_source_span(func)
            locations[name] = {
                "path": resolved,
                "line_start": line_start,
                "line_end": line_end,
            }
    return locations
