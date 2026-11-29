import inspect
from pathlib import Path
from typing import Any, TypedDict, cast

from sqlmesh.core import constants as sqlmesh_constants
from sqlmesh.core.context import Context
from sqlmesh.core.loader import SqlMeshLoader
from sqlmesh.core.snapshot.evaluator import CustomMaterialization
from sqlmesh.utils import sys_path

from src.parse.parse_utils import python_source_span


class MaterializationLocation(TypedDict):
    path: Path
    line_start: int
    line_end: int


def _registry_name(cls: type) -> str:
    return str(getattr(cls, "NAME", cls.__name__)).lower()


def materialization_locations(context: Context) -> dict[str, MaterializationLocation]:
    locations: dict[str, MaterializationLocation] = {}
    materializations_roots: list[Path] = []
    for loader in context._loaders:
        if isinstance(loader, SqlMeshLoader):
            materializations_roots.append(
                (loader.config_path / sqlmesh_constants.MATERIALIZATIONS).resolve()
            )
            with sys_path(loader.config_path):
                loader._load_materializations()
    for cls in CustomMaterialization.__subclasses__():
        resolved = Path(inspect.getfile(cast(Any, cls))).resolve()
        if any(resolved.is_relative_to(root) for root in materializations_roots):
            line_start, line_end = python_source_span(cls)
            locations[_registry_name(cls)] = {
                "path": resolved,
                "line_start": line_start,
                "line_end": line_end,
            }
    return locations
