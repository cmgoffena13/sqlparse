from pathlib import Path

from sqlmesh.core import constants as sqlmesh_constants
from sqlmesh.core.context import Context
from sqlmesh.core.loader import Loader, SqlMeshLoader
from sqlmesh.core.model import Model
from sqlmesh.core.model.schema import update_model_schemas
from sqlmesh.utils import sys_path
from sqlmesh.utils.dag import DAG


def _is_test_relative(relative_to_config: str) -> bool:
    parts = relative_to_config.split("/")
    name = parts[-1]
    return (
        parts[0] == sqlmesh_constants.TESTS
        or (name.startswith("test_") and name.endswith((".yaml", ".yml")))
        or name.endswith(("_test.yaml", "_test.yml"))
    )


def _config_roots(context: Context) -> list[Path]:
    roots = [Path(loader.config_path).resolve() for loader in context._loaders]
    return sorted(roots, key=lambda path: len(path.parts), reverse=True)


def _config_root_for(absolute: Path, config_roots: list[Path]) -> Path | None:
    matched: Path | None = None
    for root in config_roots:
        if absolute.is_relative_to(root):
            matched = root
            break
    return matched


def _path_kind(absolute: Path, config_roots: list[Path]) -> str:
    config_root = _config_root_for(absolute, config_roots)
    kind = "full"
    if config_root is not None:
        relative = absolute.relative_to(config_root).as_posix()
        top = relative.split("/", 1)[0]
        if _is_test_relative(relative):
            kind = "test"
        elif top == sqlmesh_constants.MODELS and relative.endswith((".sql", ".py")):
            kind = "incremental"
    return kind


def classify_reload_mode(
    changed_paths: set[str],
    deleted_paths: set[str],
    *,
    root: Path,
    config_roots: list[Path],
) -> str:
    mode = "none"
    workspace = root.resolve()
    for relative_path in changed_paths | deleted_paths:
        kind = _path_kind((workspace / relative_path).resolve(), config_roots)
        if kind == "test":
            continue
        if kind == "full":
            mode = "full"
            break
        if kind == "incremental":
            mode = "incremental"
    return mode


def reload_context(
    context: Context,
    root: Path,
    changed_paths: set[str],
    deleted_paths: set[str],
) -> bool:
    roots = _config_roots(context)
    mode = classify_reload_mode(
        changed_paths,
        deleted_paths,
        root=root,
        config_roots=roots,
    )
    reloaded = False
    if mode == "full":
        context.load(update_schemas=True)
        reloaded = True
    elif mode == "incremental":
        workspace = root.resolve()
        model_paths = [
            relative
            for relative in changed_paths | deleted_paths
            if _path_kind((workspace / relative).resolve(), roots) == "incremental"
        ]
        incremental_model_reload(context, root, model_paths)
        reloaded = True
    return reloaded


def incremental_model_reload(context: Context, root: Path, relative_paths: list[str]) -> None:
    existing: list[Path] = []
    deleted: list[Path] = []
    for relative in relative_paths:
        absolute = (root / relative).resolve()
        if absolute.exists():
            existing.append(absolute)
        else:
            deleted.append(absolute)
    refreshed: list[Model] = []
    by_loader: dict[Loader, list[Path]] = {}
    missing_loader = False
    for path in existing:
        loader = _loader_for_path(context, path)
        if loader is None:
            missing_loader = True
            break
        by_loader.setdefault(loader, []).append(path)
    if missing_loader:
        context.load(update_schemas=True)
    else:
        for loader, paths in by_loader.items():
            refreshed.extend(_reload_model_paths(context, loader, paths))
        if deleted:
            _drop_models_for_paths(context, deleted)
        _rebuild_dag_and_schemas(context, refreshed)


def _loader_for_path(context: Context, path: Path) -> Loader | None:
    matched: Loader | None = None
    matched_depth = -1
    for loader in context._loaders:
        config = Path(loader.config_path).resolve()
        if path.is_relative_to(config) and len(config.parts) > matched_depth:
            matched = loader
            matched_depth = len(config.parts)
    return matched


def _drop_models_for_paths(context: Context, paths: list[Path]) -> None:
    path_set = {path.resolve() for path in paths}
    for model in list(context._models.values()):
        model_path = model._path
        if model_path is not None and Path(str(model_path)).resolve() in path_set:
            del context._models[model.fqn]
    for loader in context._loaders:
        for tracked in list(loader._path_mtimes):
            if tracked.resolve() in path_set:
                del loader._path_mtimes[tracked]


def _loader_native_paths(loader: SqlMeshLoader, paths: list[Path]) -> set[Path]:
    config = Path(loader.config_path)
    config_resolved = config.resolve()
    native: set[Path] = set()
    for path in paths:
        native.add(config / path.resolve().relative_to(config_resolved))
    return native


def _reload_model_paths(context: Context, loader: Loader, paths: list[Path]) -> list[Model]:
    loaded_models: list[Model] = []
    if isinstance(loader, SqlMeshLoader):
        signals = loader._load_signals()
        selected = _loader_native_paths(loader, paths)
        sql_paths = {path for path in selected if path.suffix == ".sql"}
        python_paths = {path for path in selected if path.suffix == ".py"}
        loaded: dict[str, Model] = {}
        with sys_path(loader.config_path):
            if sql_paths:
                cache = SqlMeshLoader._Cache(loader, loader.config_path)
                loaded.update(
                    loader._load_sql_models(
                        context._macros,
                        context._jinja_macros,
                        context._audits,
                        signals,
                        cache,
                        context.gateway,
                        selected_paths=sql_paths,
                    )
                )
            if python_paths:
                loaded.update(
                    loader._load_python_models(
                        context._macros,
                        context._jinja_macros,
                        context._audits,
                        signals,
                        selected_paths=python_paths,
                    )
                )
        path_set = {path.resolve() for path in paths}
        for model in list(context._models.values()):
            model_path = model._path
            if model_path is not None and Path(str(model_path)).resolve() in path_set:
                del context._models[model.fqn]
        context._models.update(loaded)
        loaded_models = list(loaded.values())
    return loaded_models


def _rebuild_dag_and_schemas(context: Context, refreshed: list[Model]) -> None:
    context.dag = DAG()
    for model in context._models.values():
        context.dag.add(model.fqn, model.depends_on)
    update_model_schemas(context.dag, context._models, context.cache_dir)
    for model in refreshed:
        model.validate_definition()
